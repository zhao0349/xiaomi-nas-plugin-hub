# 开发交接

**当前优先事项（2026-11-15）**：已完成 **M5a · 前端工程基座与社区插件中心（`hub/web/`）全链路贯通切片**、**Issue #25 · 全仓前后端分离与前端零信任安全架构规范（[docs/SECURITY_ARCHITECTURE.md](SECURITY_ARCHITECTURE.md)）定稿落盘**、**M5b · 监控工作台切片（PR #27）**、**M5c · 存储、容器、同步、下载与备份工作台前端切片（PR #29）** 以及 **M5c 第一方后端契约全量落地与存量后端零信任安全基线收口（PR #30，分支 `feat/m5-backend-closure-and-security`）**。下一项具体工作为将 M5c 前端工作台 `live` 模式 API 调用与 7 款插件独立静态构建入口（`adapters/<id>/ui/`）及 `firstPartySocketBridge` 打包接线合流，并推进 **M5d · 全端视觉走查、无障碍审计与性能压测**。

更新日期：2026-11-16。

## 当前状态

- 已完成：
  - 整合目标、官方市场共存设计、阶段计划与开发约定。
  - **M0 基线核实**（PR #1，分支 `m0-baseline`）：核实两份上游仓库锁定提交可达（见 [upstreams.lock.json](../upstreams.lock.json)），完成许可证与再分发审计（见 [上游记录](UPSTREAMS.md)），交付 `bundle-v1` 与 `sysmon` 差异清单、协调设计及 `pcbackup` / `motrix` 上游真实契约基线（见 [架构与决策](ARCHITECTURE.md)）。
  - **M1 离线实现**（PR #2，分支 `m1-sysmon-offline`）：
    - **M1a 基础模块**（[`hub/`](../hub/)）：实现兼容 `bundle-v1` 的 OpenSSL P-256 分离签名与校验（[`hub/signing.py`](../hub/signing.py)）、清单与目录校验（[`hub/manifest.py`](../hub/manifest.py)）、`/run/lock/minas-plugin-restore.lock` 排他锁 + 临时文件原子替换的注册表协调器及单条目回滚（[`hub/registry.py`](../hub/registry.py)）、支持隔离根目录的安装/升级/卸载/事务级回滚/开机恢复管理器（[`hub/installer.py`](../hub/installer.py)）及命令行入口（[`hub/cli.py`](../hub/cli.py)）。
    - **M1b 监控包适配与恢复交接**（[`scripts/build_catalog.py`](../scripts/build_catalog.py)）：交付初始监控插件适配清单、systemd 单元、独立 Nginx 反代配置、安装事务自动部署并启用的统一受管开机恢复单元 [`xiaomi-plugin-hub-restore.service`](../adapters/hub-restore/xiaomi-plugin-hub-restore.service) 与 `/data/plugin/plugin-hub/current/hub/cli.py`，以及校核上游锁定 commit 的包构建器；完成旧恢复服务的事务级停用交接、失败回滚与重启后恢复/卸载后不复活的离线验证（后续在 Issue #7 中合并入统一的 [`adapters/devicemanager/`](../adapters/devicemanager/)）。
  - **M2a `dockerctl` 离线适配与 CI 自动化**（PR #3，分支 `m2a-dockerctl`）：
    - 新增 [`adapters/dockerctl/`](../adapters/dockerctl/)（[`spec.json`](../adapters/dockerctl/spec.json)、[`xiaomi-dockerctl.service`](../adapters/dockerctl/xiaomi-dockerctl.service)、[`xiaomi-dockerctl.conf`](../adapters/dockerctl/xiaomi-dockerctl.conf)），完成 `dockerctl`（`1.0.0-hub.1`，ID `97`，端口 `9302`）签名包构建、shebang 脚本可执行权限保留（`runtime/skopeo-container`）、旧 `/tmp/dockerctl/compose/*` 到 `/data/backup/plugins/dockerctl/compose/*` 的单向合并迁移与失败回滚，以及与 `sysmon` 和官方应用的共存、重启恢复和卸载保留用户 Compose 数据验证。
    - 新增 GitHub Actions 工作流 [`.github/workflows/ci.yml`](../.github/workflows/ci.yml)，在 Linux 环境自动执行 Markdown 链接校验、单元测试以及基于锁定上游 commit 的离线签名目录构建与安装/恢复全链路验证。
  - **M2b `pcbackup` 离线适配及状态迁移**（PR #4，分支 `m2b-pcbackup`）：
    - 新增 [`adapters/pcbackup/`](../adapters/pcbackup/)（[`spec.json`](../adapters/pcbackup/spec.json)、[`xiaomi-pcbackup.service`](../adapters/pcbackup/xiaomi-pcbackup.service)、[`xiaomi-pcbackup.conf`](../adapters/pcbackup/xiaomi-pcbackup.conf)），完成 `pcbackup`（`1.6.4-hub.1`，ID `96`，端口 `9303`）签名包构建、独立 Nginx 大文件直通反代（`client_max_body_size 256m`、`proxy_request_buffering off`、`proxy_read_timeout 3600s`）及 `PCBACKUP_DATA=/data/backup/plugins/pcbackup/state` 与 `PLUG_USER=__NAS_USER_ID__` 注入。
    - 在 [`hub/installer.py`](../hub/installer.py) 中实现与上游 `scripts/control` 对齐的单向状态迁移：仅当 `/data/backup/plugins/pcbackup/state` 尚不存在时，在停用旧 `pcbackup.service` 后从 `/home/<user>/plugin/pcbackup/etc`（或 `/data/backup/plugins/pcbackup/pcbackup/etc`）通过同级临时目录原子重命名迁移到 `/data/backup/plugins/pcbackup/state`，保留原 `etc` 作为备份；当 `/data/backup/plugins/pcbackup/state` 已存在时在升级、重装、回退与卸载中绝不覆盖。
  - **M3a `motrix` 离线适配**（PR #5，分支 `m3a-motrix`）：
    - 新增 [`adapters/motrix/`](../adapters/motrix/)（[`spec.json`](../adapters/motrix/spec.json)、[`motrix-web-proxy.service`](../adapters/motrix/motrix-web-proxy.service)、[`xiaomi-motrix.conf`](../adapters/motrix/xiaomi-motrix.conf)），完成 `motrix`（`0.3.30-hub.1`，ID `95`，端口 `8080`）签名包构建。
    - 在 [`hub/installer.py`](../hub/installer.py) 中对齐上游 `deploy/install-web-proxy.sh`、`deploy/restore.sh` 与 `scripts/control`：自动读取或生成持久化 `/data/backup/plugins/motrix/ws-ticket`（有服务组时，目录和票据归 root 与服务组所有，权限分别为 `0750`、`0640`），读取 `/data/motrix-server/data/operator-token`，在安装暂存区执行 `patch-web-assets.py` 注入插件前缀与 ticket，`launch_web_proxy.py --ticket-file` 读取票据，服务单元仅引用票据文件。代理监听 `/run/motrix-web-proxy/proxy.sock`，Nginx 配置 `xiaomi-motrix.conf` 的权限为 `0600`（同时接管归档旧 `/etc/nginx/conf.d/luci/motrix.conf`、`motrix-restore.service` 与 `restore.sh`），在安装就绪阶段同时探测 `http://127.0.0.1:8080/healthz` 与 `/run/motrix-web-proxy/proxy.sock` 的 `/healthz`，并在卸载与启动后回退时停止 `motrix-server` 容器（同时完整保留 `/data/motrix-server/data`、`/nas/pool0/<user>/data/motrix-downloads` 与 `ws-ticket`）。
  - **M3b 市场内插件统一构建与兼容验证**（PR #6，分支 `m3b-market-plugins`）：
    - 新增 [`adapters/devicemanager/spec.json`](../adapters/devicemanager/spec.json)、[`adapters/webdav/spec.json`](../adapters/webdav/spec.json)、[`adapters/qbittorrent/spec.json`](../adapters/qbittorrent/spec.json)、[`adapters/115sync/spec.json`](../adapters/115sync/spec.json) 与 [`adapters/aliyundrivesync/spec.json`](../adapters/aliyundrivesync/spec.json)，使 [`scripts/build_catalog.py`](../scripts/build_catalog.py) 支持通过 `--market-dir` 从锁定的 `nijez/xiaomi-nas-plugin-market`（`8cce2f1340ab07221072abad272beee5e0f9c715`）构建全套 9 款社区插件签名目录（不向本仓库复制任何上游源码或图标）。
    - 在 [`hub/installer.py`](../hub/installer.py) 中补齐 `manifest["requirements"]`（如 `115sync` 的 `runtime/requirements.txt` -> `/data/plugin/115-sync/current/lib`）校验与安装支持；在 [`hub/signing.py`](../hub/signing.py) 中对 ELF 二进制与 `/bin/*`（如 `webdav` 的 `runtime/bin/rclone`）自动赋予 `0755` 可执行权限并校验 `rclone` 锁定 SHA-256（`a7094d6e48c6c26cb069175ae93ee221db7dabfa18f57cb6bf3d3d5e1fb1cf3a`）；在 [`xiaomi-plugin-hub-restore.service`](../adapters/hub-restore/xiaomi-plugin-hub-restore.service) 中将 `Before=` 扩展覆盖 `nginx.service` 与全部 9 款插件服务，解决 `devicemanager`、`115sync`、`aliyundrivesync` 的 Nginx `alias /home/<user>/plugin/<uiKey>/src/ui/` 在 NAS 重启后丢失前端资源的恢复缺口。
  - **M4 体验与交付**（PR #8，分支 `m4-experience-delivery`）：
    - 在 9 款插件 `adapters/*/spec.json`、[`hub/manifest.py`](../hub/manifest.py)、[`scripts/build_catalog.py`](../scripts/build_catalog.py) 与 [`hub/installer.py`](../hub/installer.py)（`catalog_status()`）中完成统一分类（`monitoring`、`container`、`backup`、`download`、`files`）、独立同源导航元数据（`entryUrl: /plugin/<uid>/<uiKey>/`，不跨插件共享认证令牌）、版本状态（`not_installed`、`installed`、`update_available`、`external`）与官方应用只读共存状态汇总，并自动生成 `SHA256SUMS.txt`。
    - 新增自研插件中心 Web 服务 [`hub/server.py`](../hub/server.py)、响应式桌面/窄屏前端 [`hub/web/`](../hub/web/)（[`index.html`](../hub/web/index.html)、[`styles.css`](../hub/web/styles.css)、[`app.js`](../hub/web/app.js)）与服务模板 [`adapters/hub-store/`](../adapters/hub-store/)，以及固定版本签名目录完整性与隐私扫描校验器 [`scripts/verify_release.py`](../scripts/verify_release.py) 和升级回退说明（见 [部署与回退计划](DEPLOYMENT.md)）。
  - **Issue #7 整合 `sysmon` 与设备管家：单一监控插件、统一采样与 UPS 能力（新安装方案）**（分支 `fix/issue-7-unified-devicemanager`）：
    - 新增 [docs/MONITORING_MERGE.md](MONITORING_MERGE.md)，在 [`adapters/devicemanager/`](../adapters/devicemanager/) 中交付仓库自研后端 [`runtime/server.py`](../adapters/devicemanager/runtime/server.py)、响应式桌面/移动端前端 [`ui/`](../adapters/devicemanager/ui/)（[`index.html`](../adapters/devicemanager/ui/index.html)、[`styles.css`](../adapters/devicemanager/ui/styles.css)、[`app.js`](../adapters/devicemanager/ui/app.js)）、原创图标 [`assets/devicemanager.png`](../adapters/devicemanager/assets/devicemanager.png) 及部署模板 [`xiaomi-device-manager.service`](../adapters/devicemanager/xiaomi-device-manager.service) / [`xiaomi-device-manager.conf`](../adapters/devicemanager/xiaomi-device-manager.conf)。
    - 统一身份为 `devicemanager`（名称 `设备管家`，版本 `1.0.0-hub.1`，ID `11001`，端口 `18080`），持久化状态目录固定为 `/data/plugin/xiaomi-device-manager/state/`（`history.json`、`config.json`、`ups-timer.json`、`session.key`，与 `releases/` 及 systemd `RuntimeDirectory` 分离）；实现单调时钟计数器差分（CPU `/proc/stat`、物理网卡与物理磁盘 `B/s`）、多路 `hwmon`/`thermal` 传感器温度与 `fan*_input` 转速、300s 缓存 + `smartctl -n standby,0` 磁盘休眠保护、10s 缓存 Docker 只读统计、60s/1440 点历史持久化及默认关闭的 UPS 连续 300s 自动关机策略（同 `boot_id` 跨服务重启恢复计时、跨主机重启自动作废）。
    - 移除原 `adapters/sysmon/`、`xiaomi-sysmon.service` 恢复依赖与 `tests/test_sysmon_adapter.py`，标准插件目录收敛为 8 款插件（`devicemanager`、`dockerctl`、`pcbackup`、`motrix`、`webdav`、`qbittorrent`、`115sync`、`aliyundrivesync`）。
- 未开始：M5 前端重写、局域网直连管理面板、设备管家以外子插件的实机部署、云盘授权账户与本项目真实重启/OTA 验证。市场单入口的授权部署与移动网络验收已完成，见 [本轮记录](NATIVE_ENTRY.md)。
- 上游复制限制：`nijez/xiaomi-nas-plugin-market` 与 `lvmaple/minas_plugin` 均未对自编代码声明开源许可证，直接复制上游源码或分发预构建包仍为许可阻塞；本仓库仅包含自研代码与配置模板。
- 目标设备 RP05、固件 1.0.9.464 的本轮服务与访问条件已经实机核对，限制见 [本轮记录](NATIVE_ENTRY.md)。

## 下一位智能体的首个任务

1. 先读 [开发与运行环境限制](RUNTIME_CONSTRAINTS.md)，按新前端实现批次确定直连入口的协议/可信 HTTPS、登录和资源基址，再交付同时验证直连与 App 的首个页面切片。不要重开旧前端闪烁修复或继续部署旧补丁；本批文档不构成新面板部署授权。
2. 保持 `pluginhub` 唯一原生入口。[UI/UX 设计规范](UI_UX_DESIGN.md) 描述完整体验，[前端技术栈约定](FRONTEND_STACK.md) 描述交付方式；宿主差异按能力适配，不默认认定小米 App 缺失模糊效果等能力，也不固定替代视觉。重启、UPS 关机、云盘授权或其余插件部署仍须对应授权。
3. 若上游仓库（`lvmaple/minas_plugin` 或 `nijez/xiaomi-nas-plugin-market`）发布新提交并需升级锁定版本：先审计新增提交的许可证与差异，更新 [upstreams.lock.json](../upstreams.lock.json)，再运行 `scripts/build_catalog.py`、`scripts/verify_release.py` 与全量回归测试。

不得把本交接文档当作真机部署或自动合并授权。

## M5 云盘退出登录与重新授权（115、阿里云盘）

**现有行为（锁定上游源码静态核对）**。两个插件的已连接卡片都有“解除连接”，调用 `POST /api/auth/unbind`。解绑清除本插件在 NAS 上保存的令牌和账号信息，保留 App ID，把现有任务的定时开关设为关闭，允许再次发起扫码授权。该操作不删除已写入的 NAS 文件或云端文件，也未调用提供商的授权撤销接口。真实账号退出、再授权及运行中传输尚待验证。[115 解绑](https://github.com/nijez/xiaomi-nas-plugin-market/blob/8cce2f1340ab07221072abad272beee5e0f9c715/projects/xiaomi-115-sync-plugin/server.py#L422-L432) · [阿里云盘解绑](https://github.com/nijez/xiaomi-nas-plugin-market/blob/8cce2f1340ab07221072abad272beee5e0f9c715/projects/xiaomi-aliyundrive-sync-plugin/server.py#L541-L550)

**后端缺口**。两者都按插件保存一份任务列表。解绑后，状态接口仍能返回旧任务，任务路径、运行摘要和日志未按云盘账号隔离；阿里云盘任务还保留用于增量比对的文件清单。重新授权会替换当前账号，原任务可被手动运行或重新启用。解绑也没有等待已排队或运行中的传输结束。仅在页面隐藏旧任务不足以隔离账号。[115 状态与任务](https://github.com/nijez/xiaomi-nas-plugin-market/blob/8cce2f1340ab07221072abad272beee5e0f9c715/projects/xiaomi-115-sync-plugin/server.py#L312-L333) · [阿里云盘任务与增量清单](https://github.com/nijez/xiaomi-nas-plugin-market/blob/8cce2f1340ab07221072abad272beee5e0f9c715/projects/xiaomi-aliyundrive-sync-plugin/server.py#L595-L630)

**后端待实现的行为与验收**（分别适用于 115、阿里云盘）：

1. **账号归属与两项独立操作。** 同一插件一次只有一个活跃账号；以网盘提供商和可验证的稳定账号标识限定任务、日志、目录缓存、部分文件和断点的归属。App ID 是应用配置，退出账号的两种模式都保留它。更换 App ID 不迁移任务归属，不删除已同步文件。昵称或 App ID 相同不能证明是同一账号。无法确认归属的历史记录隔离停用，多账号原地切换归档待议。
2. **普通退出（默认）。** 先阻止新任务启动和定时重排，暂停排队中及运行中的任务，将可恢复的传输位置、任务状态和部分文件持久化，再使本机登录态、令牌及未完成授权会话失效。保留其他账号工作数据和文件；退出期间的旧作业不得继续写入新会话。断点未成功保存时返回失败，保留可恢复状态。A 重新授权并确认身份后可从有效断点继续；B 不能读取、调度或续传 A 的任务。
3. **退出并清理当前账号（显式选择）。** 先停止该账号全部任务和定时调度，再清空任务列表、断点、目录缓存、日志、增量清单及其他账号元数据，删除可确认属于该账号、由插件管理的临时文件和未完成产物。保留所有来源文件、已完成的本地及云端文件、其他账号的数据及插件的 App ID。按任务归属和明确记录的产物定位清理目标，不递归清空共享目录。清理前汇总已完成数据的实际存放位置，区分 NAS 与云端，支持多个目录。部分清理失败应允许针对原账号重试，所有请求完成后才报告清理成功。
4. **首次配置与手动更换 App ID。** 候选值先在内存中通过对应网盘的官方应用授权流程验证可用性（例如以该候选 ID 成功发起扫码授权，并确认平台在此步已校验应用资格；若平台延后校验，则等到可确认的步骤）。单靠格式或能生成二维码图片不足以确认可用。确认后才写入持久配置；明确无效或暂时无法验证均不得覆盖旧值，区分无效、验证暂不可用、用户授权过期。验证失败保留原账号会话与任务。有效新 ID 替换后，使用新应用重新授权；原应用的用户令牌和未完成授权不得沿用。若有活跃传输，按普通退出规则先暂停并保存断点，再切换；无法完成时保留原配置。

验收以两个独立账号与测试目录验证上述边界：A 传输中普通退出，B 登录后看不到 A 的任务，A 重登可续传；A 清理退出时，即使与 B 共用父目录，A 的部分文件与元数据清除，双方已完成文件和 B 的任务仍保留；首次提交无效 ID 不留配置，更换时提交无效 ID 或验证超时均不改变原配置，提交有效 ID 后可重新授权。运行中暂停与恢复、两家对候选 ID 的实际校验时点和真实账号授权尚待验证。

## 已解决的设计与实现问题（M0-M1 及 Issue #7）

1. **`bundle-v1` 与统一监控插件（`devicemanager`）目录/服务要求**：已通过 [`adapters/devicemanager/spec.json`](../adapters/devicemanager/spec.json)、[`xiaomi-device-manager.service`](../adapters/devicemanager/xiaomi-device-manager.service) 与 [`xiaomi-device-manager.conf`](../adapters/devicemanager/xiaomi-device-manager.conf) 统一系统监控入口（`127.0.0.1:18080`，健康探针 `/healthz`），并移除重复的 `sysmon`。
2. **注册表读改写与失败回滚协调**：[`hub/registry.py`](../hub/registry.py) 已实现 `/run/lock/minas-plugin-restore.lock` 跨进程排他锁 + 同目录临时文件 `fsync` 原子替换，校验 `pluginId` 与 `port` 冲突；安装失败回滚通过 `restore_plugin_entry` 仅在锁内恢复或移除目标插件键，不覆盖并发写入的其他插件条目。
3. **旧部署与恢复服务事务级交接**：[`hub/installer.py`](../hub/installer.py) 在安装事务内执行 `systemctl disable --now`（校验返回码）并将旧 unit 与 `/data/backup/plugins/<id>/restore.sh` 归档至 `/data/plugin/plugin-hub/migrations/<id>/`；若后续安装步骤失败则原位恢复旧 unit、脚本与启用状态。
4. **市场与插件重启恢复**：安装时自动部署 `/data/plugin/plugin-hub/current/hub/cli.py` 并渲染启用 [`xiaomi-plugin-hub-restore.service`](../adapters/hub-restore/xiaomi-plugin-hub-restore.service)，开机从 `/data/plugin/plugin-hub/state/*.json` 和 `ui-cache/` 恢复 `/home/<user>/plugin/<uiKey>/src/ui`、`www` 软链与 `.list` 条目。
5. **后续 Motrix 与 PC 备份扩展**：保持 M1 最小化，M2b 适配 `pcbackup` 时对齐上游 [scripts/control](https://github.com/lvmaple/minas_plugin/blob/3f53223f5325742cc48876ffd1f786c066e5603d/xiaomi-nas-plugin-pcbackup/scripts/control) 的 `PCBACKUP_DATA=/data/backup/plugins/pcbackup/state` 与首次从 `${HOME_DIR}/etc` 的单向状态迁移；M3 适配 `motrix` 时对齐上游 [install-web-proxy.sh](https://github.com/lvmaple/minas_plugin/blob/3f53223f5325742cc48876ffd1f786c066e5603d/xiaomi-nas-plugin-motrix/deploy/install-web-proxy.sh) 的 `motrix-web-proxy.service`（`/run/motrix-web-proxy/proxy.sock`）与容器伴随生命周期。

## 阶段完成记录

### M0 基线核实（2026-11-06）

- **分支 / PR**：`m0-baseline`（提交 `c43e99d`、`6c5c1c9`，PR #1）
- **改动行为**：新增 [upstreams.lock.json](../upstreams.lock.json) 锁定上游仓库提交与许可状态；更新 [docs/UPSTREAMS.md](UPSTREAMS.md) 与 [docs/ARCHITECTURE.md](ARCHITECTURE.md) 交付许可证审计、`bundle-v1` 与 `sysmon` 差异清单、注册表锁协调、旧恢复服务交接、重启恢复设计，以及 `pcbackup` (`PCBACKUP_DATA` / `/data/backup/plugins/pcbackup/state` / `${HOME_DIR}/etc`) 与 `motrix` (`motrix-web-proxy.service` / `/run/motrix-web-proxy/proxy.sock`) 的上游契约基线。
- **运行的验证与结果**：文档相对链接、内容一致性、[upstreams.lock.json](../upstreams.lock.json) JSON 语法与 `git diff --check` 全部通过（离线环境）。
- **尚未验证的真机条件**：目标 NAS 型号/固件、Nginx 实际加载顺序、重启后 `/etc/config/plugin` `ports` 表行为。
- **下一项具体工作**：执行 M1 离线实现。

### M1 最小共存与 `sysmon` 离线实现（2026-11-06）

- **分支 / PR**：`m1-sysmon-offline`（PR #2）
- **改动行为**：
  - M1a：新增 [`hub/`](../hub/) 包与 [`tests/test_hub_foundation.py`](../tests/test_hub_foundation.py)，实现 P-256 分离签名构建/校验、带锁 `.list` 合并、冲突检查与单键回滚、隔离根目录安装/升级/卸载/回滚与受管恢复。
  - M1b：新增 `adapters/sysmon/`（后于 Issue #7 合并移除）、[`adapters/hub-restore/`](../adapters/hub-restore/)、[`scripts/build_catalog.py`](../scripts/build_catalog.py) 与 `tests/test_sysmon_adapter.py`，完成初始监控插件签名包构建、旧 `sysmon-restore.service` 事务级交接与失败还原、安装期部署 `/data/plugin/plugin-hub/current/hub/cli.py` 与 `xiaomi-plugin-hub-restore.service`，以及模拟重启恢复验证。
- **运行的验证与结果**（Windows 11 / PowerShell 7 / Python 3.14.10 / OpenSSL 3.5.9 离线环境）：
  - `python -X utf8 -m unittest discover -s tests -v`：7 项测试全部通过（签名防篡改、官方条目保留与 ID/端口冲突拦截、隔离目录安装/升级/卸载、并发写入下失败回滚保留其他条目与旧版本、上游锁定 commit 校验、旧恢复服务交接失败回滚与停用失败阻断、已部署 `/data/plugin/plugin-hub/current/hub/cli.py` 重启恢复与卸载后不复活）。
  - 使用本地检出的 `lvmaple/minas_plugin`（`3f53223f5325742cc48876ffd1f786c066e5603d`）执行 `scripts/build_catalog.py` 构建签名目录并运行 `python -X utf8 -m hub.cli ... install/inventory/restore/uninstall sysmon`：全部通过。
  - 文档相对链接校验与 `git diff --check`：通过。
- **尚未验证的真机条件**：目标 NAS 型号/固件上 `xiaomi-sysmon.service`、`xiaomi-plugin-hub-restore.service` 与 `xiaomi-sysmon.conf` 的实际 systemd/Nginx 重载、`plugin.cgi` 下静态资源加载、真实重启后与官方市场共存表现。
- **下一项具体工作**：进入 M2a（`dockerctl` 离线适配）。

### M2a `dockerctl` 离线适配与 CI 自动化（2026-11-06）

- **分支 / PR**：`m2a-dockerctl`（PR #3）
- **改动行为**：
  - 新增 [`adapters/dockerctl/spec.json`](../adapters/dockerctl/spec.json)、[`xiaomi-dockerctl.service`](../adapters/dockerctl/xiaomi-dockerctl.service) 与 [`xiaomi-dockerctl.conf`](../adapters/dockerctl/xiaomi-dockerctl.conf)，将 `dockerctl`（`1.0.0-hub.1`，ID `97`，端口 `9302`）纳入 [`scripts/build_catalog.py`](../scripts/build_catalog.py) 默认构建列表。
  - 更新 [`hub/signing.py`](../hub/signing.py) 对含 `#!` shebang 的无后缀脚本（如 `runtime/skopeo-container`）自动赋予 `0755` 可执行权限；更新 [`hub/installer.py`](../hub/installer.py) 支持旧 `/tmp/dockerctl/compose/*` 到 `/data/backup/plugins/dockerctl/compose/*` 的单向合并迁移（已存在项目不覆盖；新服务启动前若安装失败则撤销本次新增迁移目录，新服务启动后若失败则必须先确认新服务已停止再执行程序回退并保留最新迁移/写入数据，若停止确认失败则中止破坏性回退以防止双写入者并发），并将 systemd/Nginx 模板写出统一规范为 LF 换行。
  - 更新 [`adapters/hub-restore/xiaomi-plugin-hub-restore.service`](../adapters/hub-restore/xiaomi-plugin-hub-restore.service) 的 `Before=` 顺序包含 `xiaomi-dockerctl.service`，新增 [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) 与 [`tests/test_dockerctl_adapter.py`](../tests/test_dockerctl_adapter.py)。
- **运行的验证与结果**（Windows 11 / PowerShell 7 / Python 3.14.10 / OpenSSL 3.5.9 离线环境 + GitHub Actions Ubuntu CI）：
  - `python -X utf8 -m unittest discover -s tests -v`：10 项测试全部通过。
  - 使用本地检出的 `lvmaple/minas_plugin`（`3f53223f5325742cc48876ffd1f786c066e5603d`）执行 `scripts/build_catalog.py` 构建含 `sysmon` + `dockerctl` 的签名目录，并验证隔离安装、重启恢复与卸载保留 Compose 数据。
  - 文档相对链接校验与 `git diff --check`：通过。
- **尚未验证的真机条件**：目标 NAS 上 `/data/docker/docker` 实际容器列表/启停/Compose 操作、`skopeo-container` 远端镜像摘要探测及 Nginx `/plugin/u<uid>/dockerctl/api/` 反代延迟。
- **下一项具体工作**：进入 M2b（`pcbackup` 离线适配及状态迁移）。

### M2b `pcbackup` 离线适配及状态迁移（2026-11-06）

- **分支 / PR**：`m2b-pcbackup`（PR #4）
- **改动行为**：
  - 新增 [`adapters/pcbackup/spec.json`](../adapters/pcbackup/spec.json)、[`xiaomi-pcbackup.service`](../adapters/pcbackup/xiaomi-pcbackup.service) 与 [`xiaomi-pcbackup.conf`](../adapters/pcbackup/xiaomi-pcbackup.conf)，将 `pcbackup`（`1.6.4-hub.1`，ID `96`，端口 `9303`）纳入 [`scripts/build_catalog.py`](../scripts/build_catalog.py) 默认构建列表与 [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) 全链路验证。
  - 更新 [`hub/installer.py`](../hub/installer.py) 支持 `pcbackup` 首次从 `/home/<user>/plugin/pcbackup/etc` 到 `/data/backup/plugins/pcbackup/state` 的原子单向状态迁移（先停用旧 `pcbackup.service` 冻结写入，通过 `.state-migrate-*` 临时目录拷贝并原子替换；若在新服务启动前安装失败则自动清理新创建的 `state` 并还原旧服务，若新服务已启动则必须先确认新服务停止再回退程序并保留最新状态，停止确认失败时中止破坏性回退防止双写入者并发；若 `/data/backup/plugins/pcbackup/state` 已存在则绝不覆盖）。
  - 更新 [`adapters/hub-restore/xiaomi-plugin-hub-restore.service`](../adapters/hub-restore/xiaomi-plugin-hub-restore.service) 的 `Before=` 顺序包含 `xiaomi-pcbackup.service`，新增 [`tests/test_pcbackup_adapter.py`](../tests/test_pcbackup_adapter.py)。
- **运行的验证与结果**（Windows 11 / PowerShell 7 / Python 3.14.10 / OpenSSL 3.5.9 离线环境 + GitHub Actions Ubuntu CI）：
  - `python -X utf8 -m unittest discover -s tests -v`：13 项测试全部通过。
  - 使用本地检出的 `lvmaple/minas_plugin`（`3f53223f5325742cc48876ffd1f786c066e5603d`）执行 `scripts/build_catalog.py` 构建含 `sysmon` + `dockerctl` + `pcbackup` 的签名目录，并验证隔离安装、状态迁移、升级不覆盖最新任务/断点、重启恢复与卸载保留用户状态。
  - 文档相对链接校验与 `git diff --check`：通过。
- **尚未验证的真机条件**：目标 NAS 上真实浏览器/原生桥接分块上传、`proxy_request_buffering off` 下的大目录增量与断点续传、`/nas/pool0/<user>/data` 实际落盘权限。
- **下一项具体工作**：进入 M3a（`motrix` 离线适配）。

### M3a `motrix` 离线适配（2026-11-06）

- **分支 / PR**：`m3a-motrix`（PR #5）
- **改动行为**：
  - 新增 [`adapters/motrix/spec.json`](../adapters/motrix/spec.json)、[`motrix-web-proxy.service`](../adapters/motrix/motrix-web-proxy.service) 与 [`xiaomi-motrix.conf`](../adapters/motrix/xiaomi-motrix.conf)，将 `motrix`（`0.3.30-hub.1`，ID `95`，端口 `8080`）纳入 [`scripts/build_catalog.py`](../scripts/build_catalog.py) 默认构建列表与 [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) 全链路验证。
  - 更新 [`hub/installer.py`](../hub/installer.py) 支持 `motrix` 的持久化 `/data/backup/plugins/motrix/ws-ticket` 管理、`/data/motrix-server/data/operator-token` 读取、安装期调用 `patch-web-assets.py` 将前端静态资源打补丁后写入 `ui-cache/motrix` 与 `/home/<user>/plugin/motrix/src/ui`、接管归档旧 `/etc/nginx/conf.d/luci/motrix.conf` 与 `motrix-restore.service`、设置 `xiaomi-motrix.conf` 权限为 `0600`，在安装与开机恢复时协调 `motrix-server` 容器与 `ensure-egress.sh`，在安装就绪阶段双端校验容器端口 `127.0.0.1:8080/healthz` 与代理 Unix socket `/run/motrix-web-proxy/proxy.sock`（`/healthz`），并在卸载或安装失败回退时停止 `motrix-server` 容器（若停止确认失败则中止破坏性回退）。
  - 更新 [`adapters/hub-restore/xiaomi-plugin-hub-restore.service`](../adapters/hub-restore/xiaomi-plugin-hub-restore.service) 的 `Before=` 顺序包含 `motrix-web-proxy.service`，新增 [`tests/test_motrix_adapter.py`](../tests/test_motrix_adapter.py)。
- **运行的验证与结果**（Windows 11 / PowerShell 7 / Python 3.14.10 / OpenSSL 3.5.9 离线环境 + GitHub Actions Ubuntu CI）：
  - `python -X utf8 -m unittest discover -s tests -v`：16 项测试全部通过。
  - 使用本地检出的 `lvmaple/minas_plugin`（`3f53223f5325742cc48876ffd1f786c066e5603d`）执行 `scripts/build_catalog.py` 构建含 `sysmon` + `dockerctl` + `pcbackup` + `motrix` 的四插件签名目录，并实测真实上游 `patch-web-assets.py` 资源补丁、隔离安装、重启恢复与卸载保留下载数据。
  - 文档相对链接校验与 `git diff --check`：通过。
- **尚未验证的真机条件**：目标 NAS 上 `ghcr.io/agalwood/motrix-server:2.0.0-beta.40` 容器实际运行、`iptables` `MOTRIX_EGRESS` 出网规则、真实 HTTP/BT 下载任务暂停继续与落盘、WebSocket `/rpc/events` 事件推送。
- **下一项具体工作**：进入 M3b（按需插件契约兼容验证）。

### M3b 市场内插件统一构建与兼容验证（2026-11-06）

- **分支 / PR**：`m3b-market-plugins`（PR #6）
- **改动行为**：
  - 新增 [`adapters/devicemanager/spec.json`](../adapters/devicemanager/spec.json)（ID `11001`，端口 `18080`）、[`adapters/webdav/spec.json`](../adapters/webdav/spec.json)（ID `11003`，端口 `18120`）、[`adapters/qbittorrent/spec.json`](../adapters/qbittorrent/spec.json)（ID `11004`，端口 `18122`）、[`adapters/115sync/spec.json`](../adapters/115sync/spec.json)（ID `1000`，端口 `18115`）与 [`adapters/aliyundrivesync/spec.json`](../adapters/aliyundrivesync/spec.json)（ID `1002`，端口 `18117`），扩展 [`scripts/build_catalog.py`](../scripts/build_catalog.py) 支持 `--market-dir` 与 `--allow-missing-rclone`，实现从两份锁定上游提交一并生成 9 款社区插件签名目录。
  - 更新 [`hub/installer.py`](../hub/installer.py) 新增 `_install_requirements()`，支持 `115sync` 的 `requirements: "runtime/requirements.txt"` 校验与 `--target <release/lib>` 依赖安装；更新 [`hub/signing.py`](../hub/signing.py) 对 ELF 二进制及 `/bin/*` 赋予 `0755` 权限；更新 [`xiaomi-plugin-hub-restore.service`](../adapters/hub-restore/xiaomi-plugin-hub-restore.service) 的 `Before=` 覆盖 `nginx.service` 与全部 9 款受管插件服务，确保开机在 Nginx 与各插件服务启动前恢复 `/home/<user>/plugin/<uiKey>/src/ui`；新增 [`tests/test_market_plugins.py`](../tests/test_market_plugins.py) 并更新 [`.github/workflows/ci.yml`](../.github/workflows/ci.yml)。
- **运行的验证与结果**（Windows 11 / PowerShell 7 / Python 3.14.10 / OpenSSL 3.5.9 离线环境 + GitHub Actions Ubuntu CI）：
  - `python -X utf8 -m unittest discover -s tests -v`：19 项测试全部通过。
  - 使用本地检出的 `lvmaple/minas_plugin`（`3f53223f5325742cc48876ffd1f786c066e5603d`）与 `nijez/xiaomi-nas-plugin-market`（`8cce2f1340ab07221072abad272beee5e0f9c715`）执行 `scripts/build_catalog.py` 构建 9 款插件签名目录，完成全 9 款插件与官方应用（`baidupan`、`xunlei`）共存安装、模拟重启恢复与卸载保留持久化数据验证。
  - 文档相对链接校验与 `git diff --check`：通过。
- **尚未验证的真机与授权账户条件**：
  - `115sync` / `aliyundrivesync`：需用户真实 115 OpenAPI / 阿里云盘扫码授权账户及外网可达环境以验证真实云端目录同步、断点续传与令牌刷新（未伪造授权完成）。
  - `webdav`：需在 ARM64 NAS 真机放入经校验的 `rclone-v1.75.0-linux-arm64` 二进制（SHA-256 `a7094d6e48c6c26cb069175ae93ee221db7dabfa18f57cb6bf3d3d5e1fb1cf3a`）并验证客户端证书 DN 校验与远端 WebDAV 定时备份任务。
  - `qbittorrent`：需在 NAS 真机 Docker 环境拉取 `ghcr.io/linuxserver/qbittorrent` 镜像并验证磁力/种子真实下载与 `--stop-owned` 容器回收。
  - `devicemanager`：需在 NAS 真机验证 `/usr/sbin/smartctl` 磁盘健康与 `/data/docker/docker` 实时容器采样。
- **下一项具体工作**：进入 M4（体验收敛、分类/状态元数据与可验证交付文档）。

### M4 体验收敛、响应式插件中心与可验证交付（2026-11-06）

- **分支 / PR**：`m4-experience-delivery`（PR #8）
- **改动行为**：
  - 为全部 9 款插件（[`adapters/*/spec.json`](../adapters/)）与 [`scripts/build_catalog.py`](../scripts/build_catalog.py) 增加统一分类（`monitoring`、`container`、`backup`、`download`、`files`）、独立同源导航元数据（`navigation.entryPath` / `sortid` / `urls`）及自动生成的 `SHA256SUMS.txt`；在 [`hub/installer.py`](../hub/installer.py) 中新增 `catalog_status()` 并在 [`hub/cli.py`](../hub/cli.py) 中新增 `status` 子命令。
  - 新增自研插件中心服务 [`hub/server.py`](../hub/server.py)、响应式桌面/移动端前端 [`hub/web/`](../hub/web/)（含 `@media (max-width: 640px)` 窄屏布局、分类筛选、官方应用只读共存栏、独立同源打开入口与 CSRF 保护的安装/升级/卸载操作）及部署模板 [`adapters/hub-store/`](../adapters/hub-store/)。
  - 新增发布包与仓库隐私/完整性校验器 [`scripts/verify_release.py`](../scripts/verify_release.py) 与回归测试 [`tests/test_m4_experience_and_delivery.py`](../tests/test_m4_experience_and_delivery.py)，更新 [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) 与 [部署与回退计划](DEPLOYMENT.md)。
- **运行的验证与结果**（Windows 11 / PowerShell 7 / Python 3.14.10 / OpenSSL 3.5.9 离线环境 + GitHub Actions Ubuntu CI）：
  - `python -X utf8 -m unittest discover -s tests -v`：本阶段当时的 23 项测试全部通过。
  - 使用本地检出的 `lvmaple/minas_plugin`（`3f53223f5325742cc48876ffd1f786c066e5603d`）与 `nijez/xiaomi-nas-plugin-market`（`8cce2f1340ab07221072abad272beee5e0f9c715`）构建 9 款签名包并执行 `scripts/verify_release.py`，31 项文件校验和、分离签名、包内清单与隐私扫描全部通过。
  - 文档相对链接校验与 `git diff --check`：通过。
- **尚未验证的真机与授权账户条件**：真机客户端 WebView 渲染、真机重启与 OTA 兼容性、`115sync` / `aliyundrivesync` 真实云盘账号授权、`webdav` ARM64 `rclone` 真机运行及 `motrix` / `qbittorrent` 真机容器下载落盘。
- **下一项具体工作**：执行 Issue #7（整合 `sysmon` 与设备管家为单一监控插件）。

- 插件中心在身份冲突、缺少会话和 CSRF 错误时均在拒绝响应前只读取一次请求体。

### Issue #7 整合 `sysmon` 与设备管家（2026-11-06）

- **分支 / PR**：`fix/issue-7-unified-devicemanager`
- **改动行为**：
  - 批次 A：新增 [docs/MONITORING_MERGE.md](MONITORING_MERGE.md) 并更新 [docs/ARCHITECTURE.md](ARCHITECTURE.md)，明确 `devicemanager`（`1.0.0-hub.1`，ID `11001`，端口 `18080`）单一监控身份、`/data/plugin/xiaomi-device-manager/state/` 持久目录、接口契约（`GET /healthz`、`GET /api/live`、`GET /api/details`、`POST /api/ups/policy`）与默认关闭的 UPS 自动关机策略。
  - 批次 B：新增 [`adapters/devicemanager/runtime/server.py`](../adapters/devicemanager/runtime/server.py) 与 [`tests/test_devicemanager_monitoring.py`](../tests/test_devicemanager_monitoring.py)，实现单调时钟差分采样、多传感器温度与风扇转速、300s 缓存 + `smartctl -n standby,0` 休眠保护、10s 缓存 Docker 只读统计、60s/1440 点历史落盘与 `UpsMonitor`（默认关闭、连续 300s 阈值、同 `boot_id` 跨服务重启恢复、跨主机重启作废、30s 重试节流）。
  - 批次 C：新增 [`adapters/devicemanager/xiaomi-device-manager.service`](../adapters/devicemanager/xiaomi-device-manager.service)、[`adapters/devicemanager/xiaomi-device-manager.conf`](../adapters/devicemanager/xiaomi-device-manager.conf) 与 [`adapters/devicemanager/ui/`](../adapters/devicemanager/ui/)（[`index.html`](../adapters/devicemanager/ui/index.html)、[`styles.css`](../adapters/devicemanager/ui/styles.css)、[`app.js`](../adapters/devicemanager/ui/app.js)），支持 `/plugin/<user>/devicemanager/*` 路由、客户端证书头校验、会话 Cookie + CSRF 令牌保护及桌面/窄屏仪表盘展示。
  - 批次 D：新增原创图标 [`adapters/devicemanager/assets/devicemanager.png`](../adapters/devicemanager/assets/devicemanager.png)，更新 [`adapters/devicemanager/spec.json`](../adapters/devicemanager/spec.json)、[`scripts/build_catalog.py`](../scripts/build_catalog.py)、[`hub/installer.py`](../hub/installer.py) 与 [`adapters/hub-restore/xiaomi-plugin-hub-restore.service`](../adapters/hub-restore/xiaomi-plugin-hub-restore.service)，一次性删除 `adapters/sysmon/` 与 `tests/test_sysmon_adapter.py`，将标准插件目录收敛为 8 款插件。
  - 批次 E：更新全量离线测试、CI 工作流 [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) 与交接文档，完成 8 插件目录构建、签名与隐私校验及生命周期验证。
- **运行的验证与结果**（Windows 11 / PowerShell 7 / Python 3.14.10 / OpenSSL 3.5.9 离线环境）：
  - `python -X utf8 -m unittest discover -s tests -v`：本阶段当时的 27 项测试全部通过。
  - 使用本地检出的 `lvmaple/minas_plugin`（`3f53223f5325742cc48876ffd1f786c066e5603d`）与 `nijez/xiaomi-nas-plugin-market`（`8cce2f1340ab07221072abad272beee5e0f9c715`）构建 8 款签名包并执行 `scripts/verify_release.py`：28 项文件校验和、分离签名、包内清单与 59 项仓库源码隐私扫描全部通过。
  - 文档相对链接校验与 `git diff --check`：通过。
- **尚未验证的真机条件**：目标固件 UCI/传感器、SMART 休眠行为、Docker 只读统计、客户端认证与实际开机顺序；UPS 自动关机先使用模拟执行器验证，真实断电/关机须有明确测试授权。
- 设备管家的 UPS 策略接口同样覆盖三种认证拒绝路径，拒绝响应前只读取一次请求体。
- 合并后的主干共发现 30 项单元测试。下一项工作见上文“下一位智能体的首个任务”。

## RP05 实机验收补记（2026-11-07）

固件 1.0.9.464 上，社区市场和设备管家均能启动。正常目录更新期间，plugincenter 将用户列表中的两个社区条目标为已下架并执行卸载。后续客户端 info 查询对应的 CGI 响应错误码为 5000。原生客户端入口验收仍未通过。

市场目录现在会区分本地托管记录与用户注册条目：注册条目消失后显示“客户端入口已移除”，保留卸载操作。下一步须确认独立于官方目录同步的受支持登记方式；系统启动脚本中的本地 MPK 安装用于系统插件，尚无证据表明社区签名包可通过该路径注册。

### 单入口修复与远程验收（2026-11-08）

- 分支：`codex/native-market-entry`。独立 CGI 保留固件认证，在读取层组合所有者的 `pluginhub` 列表和详情；不写用户列表或共享目录缓存。市场页面和后端逐次校验项目白名单。实现、资源清单及撤下步骤见 [单入口记录](NATIVE_ENTRY.md)。
- 验证：新增 4 项和既有 5 项相关回归通过；NAS 官方 Lua 处理函数验收通过；真实 HTTPS 认证链、家人拒绝访问、官方刷新后立即读取均通过。用户已确认所有者手机移动网络打开成功。
- 收尾：Nginx、Docker、社区市场 active，设备管家 inactive。部署基线仅留在设备项目备份目录；官方条目完整保留。无重启、无子插件部署。
- 下一项：子插件仅采用社区托管状态与导航，随后分批实机验收；当前交付不声称全插件或重启/OTA 验收完成。

### 旧前端客户端兼容与设备管家往返（2026-11-08）

- 分支：`codex/legacy-client-navigation`。详细根因、资源变化与证据见 [旧前端客户端验收](LEGACY_CLIENT_ACCEPTANCE.md)。
- 验证：19 项相关回归、固件 Lua 读取扩展、设备内认证链与四类客户端列表规则重放通过；正常官方刷新后两账户列表不变。手机图标及设备管家进入/返回已确认正常；最终桌面 GUI 结果待正常重开客户端后复核。
- 收尾：两个项目服务、Nginx 和 Docker 均 active；设备管家版本 `1.0.0-hub.2`，官方用户列表仅保留原有官方键，市场为唯一原生入口。白名单及设备管家配置与签名状态保留。

### M5a 前端工程基座与社区插件中心全链路切片（2026-11-08）

- **分支 / PR**：`feat/m5a-hub-store-frontend`（PR #24）
- **改动行为**：
  - 建立前端工程基座（[`.nvmrc`](../.nvmrc)、[`package.json`](../package.json)、[`package-lock.json`](../package-lock.json)、[`tsconfig.json`](../tsconfig.json)、[`vite.config.mts`](../vite.config.mts)），配置 `base: "./"`、`build.target: "es2020"`、确定性输出至 [`hub/web/assets/hub-store.js`](../hub/web/assets/hub-store.js) 与 [`hub/web/styles.css`](../hub/web/styles.css)。
  - 新增纯函数模块与 `node --test` 单元测试（[`frontend/src/lib/navigation.ts`](../frontend/src/lib/navigation.ts)、[`frontend/src/lib/modalStack.ts`](../frontend/src/lib/modalStack.ts)、[`frontend/src/lib/pluginCardState.ts`](../frontend/src/lib/pluginCardState.ts)），新增同步外链零闪烁初始化脚本 [`hub/web/theme-init.js`](../hub/web/theme-init.js)（遵循 `script-src 'self'` CSP，检测 `backdrop-filter: blur(16px)` 与触控能力，不因小米宿主标识误关闭模糊）。
  - 实现 M5a 共享原语与 [`hub/web/`](../hub/web/) HyperGlass 社区插件中心：双主题色彩变量（Daylight Frosted Ceramic / Obsidian Liquid Glass）、固定 `16px` 像素排版基准、自绘双色调 SVG 图标体系（[`HyperGlassIcon.tsx`](../frontend/src/components/HyperGlassIcon.tsx)）、分段控制器（[`SegmentedControl.tsx`](../frontend/src/components/SegmentedControl.tsx)）、三段式多层模态框栈（[`ModalStack.tsx`](../frontend/src/components/ModalStack.tsx)，支持 `Tab` 焦点陷阱、`Escape` 逐层关闭与关闭后焦点归还触发控件）、单行官方应用只读共存栏与五态（含 `entry_missing`）插件卡片（[`PluginCard.tsx`](../frontend/src/components/PluginCard.tsx)，版本行内联 `[↑ 升级]` / `[↺ 回退至仓库版]`、`<button type="button">` 按钮契约及 `#managedPluginView` Shadow DOM `appendChild` + `ignore="true"` 子插件挂载）。
  - 在 [`hub/native_entry.py`](../hub/native_entry.py)、[`hub/server.py`](../hub/server.py) 与 Nginx 反代模板中补齐无尾斜杠入口 `302` 规范化重定向（保留 query string）、`/assets/*` 与 `/theme-init.js` 静态资源类型及 `Cache-Control: no-store`，并新增局域网直连白名单管理员登录/登出接口（`POST /api/auth/login`、`POST /api/auth/logout`）。
- **运行的验证与结果**：
  - `npm run typecheck && npm run test:unit && npm run build`：TypeScript 类型检查、12 项前端纯逻辑单元测试与 Vite 生产构建全部通过。
  - `python3 -X utf8 -m unittest discover -s tests -v`：40 项单元与集成测试（含 `test_frontend_build_gate.py` 锁定 Node 22 / `npm ci` / `typecheck` / `test:unit` / `build` 与产物一致性门禁）（含无尾斜杠重定向、受管子插件 Shadow DOM 挂载与清理、局域网直连登录/CSRF 校验及离线发布包校验）全部通过。
  - Playwright 真实浏览器（桌面 `1440x900` 与窄屏 `390x844`）端到端验证：从无尾斜杠 `/plugin/u10001/pluginhub?from=test` 启动真实 `hub/server.py`，验证 `302` 重定向、相对路径静态资源与 API 请求、亮暗主题切换、键盘打开卸载确认弹窗、`Tab` 焦点循环、`Escape` 单层关闭与焦点归还触发按钮，控制台零报错。
- **尚未验证的真机条件**：新构建 `hub/web/` 产物尚未推送至真机部署目录进行小米桌面端/手机端 WebView 实机回归。
- **下一项具体工作**：推进 **Issue #25 · 全仓前后端分离与前端零信任安全架构规范落盘** 及后续模块量尺与 **M5b · 监控工作台切片**。

### Issue #25 全仓前后端分离与前端零信任安全架构规范落盘（2026-11-08）

- **分支 / PR**：`docs/issue-25-security-architecture`
- **改动行为**：
  - 新增 [docs/SECURITY_ARCHITECTURE.md](SECURITY_ARCHITECTURE.md)，将 Issue #25 定稿的“一文双层”全仓安全架构规范（6 条上位安全公理、8 个工程控制维度、7 项模块与 PR 必过安全门禁及三步推进路线）正式固化为仓库权威文档。
  - 更新 [AGENTS.md](../AGENTS.md)、[README.md](../README.md) 与 [docs/ARCHITECTURE.md](ARCHITECTURE.md)，建立安全架构基线的阅读入口与技术边界索引。
- **运行的验证与结果**：
  - 全仓 Markdown UTF-8 编码无损校验（零 `\ufffd` 替换字符）、相对链接可达性校验与 `git diff --check` 全部通过。
  - `python3 -X utf8 -m unittest discover -s tests -v` 全量单元与集成测试通过。
- **尚未验证的真机条件**：本批次为纯架构规范文档落盘（第一步“锁定尺子”），各存量模块的实际合规差距（Gap List）与固件 `DEV_TYPE` 等标记为 `[EVIDENCE_PENDING]` 的底层证据将在第二步“全面量尺”及实机阶段逐项核验。
- **下一项具体工作**：按 [docs/SECURITY_ARCHITECTURE.md](SECURITY_ARCHITECTURE.md) §4.2 开展存量模块安全合规量尺（Gap List）并推进 **M5b · 监控工作台切片**。

### M5b 监控工作台切片与共享图表/进度条原语闭环（2026-11-08）

- **分支 / PR**：`feat/m5b-devicemanager-frontend`（PR #27）
- **改动行为**：
  - 新增纯逻辑与状态派生模块 [`frontend/src/lib/deviceManagerState.ts`](../frontend/src/lib/deviceManagerState.ts) 及单元测试 [`frontend/src/lib/deviceManagerState.test.ts`](../frontend/src/lib/deviceManagerState.test.ts)：
    - 双通道单调递增请求序号追踪器（`createPollingSequenceTracker` / `issueChannelRequest` / `acceptChannelResponse`），严格按通道请求序号丢弃乱序旧响应，不依赖 `sampledAtMs` 墙钟比较（消除 NTP/手动时钟回拨导致前端界面冻结风险，符合 [docs/SECURITY_ARCHITECTURE.md](SECURITY_ARCHITECTURE.md) §3.4）。
    - 三语义进度条状态模型（`deriveProgressBarModel`）：覆盖容量/负载型（`< 75%` 常规、`75%–89%` 琥珀预警、`>= 90%` 绯红告警 + 文字标签）、任务完成度型（`0%–99%` 主色蓝、`100%` 未经服务端确认保持主色蓝并标注 `已传输 100% · 正在确认`、仅服务端确认 `completed` 转翡翠绿 `已完成`）与 UPS 关机倒计时型（按 `elapsedSec / shutdownAfterSec` 从左向右填充，始终采用高显著度红橙渐变并显示 `预计 MM 分 SS 秒 后安全关机` 与 `已等待 MM 分 SS 秒 / 阈值 05 分 00 秒`）。
    - UPS 三维正交状态模型（`deriveUpsPanelModel`）：解耦供电来源（`ADAPTER | UPS`）、硬件健康（`HEALTH | UNHEALTH`）与保护策略开关（`policyEnabled`），在 `state === "UPS"` 或 `health === "UNHEALTH"` 时自动将 UPS 面板动态顶置（Top-Promotion）至 6 卡片概览区上方，并明确说明关闭策略开关后立即清除倒计时且后续断电不再自动关机。
    - 分区缓存新鲜度时间戳、SMART `standby: true` 磁盘休眠保护提示（`休眠中 · 本次未读取 SMART（未唤醒磁盘）`）、`miot_central` 系统核心容器受保护徽标与 24 小时交互趋势图几何计算及跨轮询锁定采样点对账（`deriveChartGeometry` / `reconcileSelectedPoint`）。
  - 新增共享原语 [`frontend/src/components/ProgressBar.tsx`](../frontend/src/components/ProgressBar.tsx)、[`frontend/src/components/InteractiveChart.tsx`](../frontend/src/components/InteractiveChart.tsx)（外层毛玻璃卡片 + 内层 `--surface-recessed` 高对比度凹槽画布、支持鼠标悬停十字准星与移动端点击锁定采样点、`touch-action: pan-y` 保留纵向滚动、轮询刷新不重置选中点），并在 [`frontend/src/components/HyperGlassIcon.tsx`](../frontend/src/components/HyperGlassIcon.tsx) 中补齐硬件与遥测自绘双色调 SVG 图标。
  - 新增 [`frontend/src/DeviceManagerApp.tsx`](../frontend/src/DeviceManagerApp.tsx) 与独立入口 [`frontend/src/devicemanager-main.tsx`](../frontend/src/devicemanager-main.tsx)，更新 [`vite.config.mts`](../vite.config.mts)、[`adapters/devicemanager/ui/`](../adapters/devicemanager/ui/)（[`index.html`](../adapters/devicemanager/ui/index.html)、[`app.js`](../adapters/devicemanager/ui/app.js)、[`standalone.js`](../adapters/devicemanager/ui/standalone.js)、[`theme-init.js`](../adapters/devicemanager/ui/theme-init.js)、[`styles.css`](../adapters/devicemanager/ui/styles.css)、[`assets/devicemanager.js`](../adapters/devicemanager/ui/assets/devicemanager.js)）与 [`tests/test_frontend_build_gate.py`](../tests/test_frontend_build_gate.py)，使 `npm run build` 同时生成 `hub/web/` 与 `adapters/devicemanager/ui/` 两个完全独立的静态资源闭包，同时支持独立路由（`/plugin/<uid>/devicemanager/`）与插件中心 `#managedPluginView` Shadow DOM 挂载及清理。
- **前后端分离与后端交接说明**：
  - **M5b 后端契约核对**：现有 [`adapters/devicemanager/runtime/server.py`](../adapters/devicemanager/runtime/server.py) 的 `GET /api/live`、`GET /api/details`、`POST /api/ups/policy` 与嵌套静态资源解析（`_resolve_static` 支持 `ui/assets/devicemanager.js`、`ui/theme-init.js`、`ui/styles.css`）已完整满足 M5b 前端全部数据与安全头（`script-src 'self'; style-src 'self'`）需求，无需大规模后端改造。
  - **留待后端专项智能体跟进的事项**（按计划在 M5b、M5c 前端完成后统一处理）：
    1. 历史代码安全基线合规修正：对照 [docs/SECURITY_ARCHITECTURE.md](SECURITY_ARCHITECTURE.md) 对 M5a 及更早阶段遗留的后端/脚本模块开展系统性量尺与修正。
    2. M5c 各业务插件后端配合项：`115sync` / `aliyundrivesync` 的按云盘账号隔离任务/断点及两级退出登录 API（见上文“M5 云盘退出登录与重新授权”章节）、`dockerctl` 预设应用目录与容器操作错误原因枚举、`webdav` 与 `pcbackup` 路径/操作意图白名单校验。
- **运行的验证与结果**：
  - `npm run typecheck && npm run test:unit && npm run build`：TypeScript 类型检查、24 项前端纯逻辑单元测试（5 个测试套件）与双端静态闭包生产构建全部通过。
  - `python3 -X utf8 -m unittest discover -s tests -v`：40 项单元与集成测试（含扩展后的 `test_frontend_build_gate.py`、`test_devicemanager_monitoring.py`、`test_native_entry.py` 及 `tests/device_manager_view.cjs`）全部通过。
  - Playwright 真实无头浏览器（桌面 `1440×900` 与移动端 `390×844`）端到端验证：验证 6 卡片 Bento 实时遥测、UPS 正常市电底置与断电倒计时自动顶置（`top-promoted` / `case_b_ups_countdown`）、24 小时凹槽趋势图渲染、SMART 休眠保护横幅、Docker `miot_central` 系统受保护徽标、深浅色主题切换及移动端 `390px` 视口零横向溢出（`scrollWidth === innerWidth === 390`），控制台零报错。
- **尚未验证的真机条件**：新构建的 `adapters/devicemanager/ui/` HyperGlass 静态资源尚未推送至 RP05 真机进行小米客户端 WebView 实机回归。
- **下一项具体工作**：推进 **M5c · 存储、容器、同步与备份工作台切片（`dockerctl`、`pcbackup`、`webdav`、`115sync`、`aliyundrivesync`）**。

### M5c 存储、容器、同步、下载与备份工作台切片（2026-11-09）

- **分支 / PR**：`feat/m5c-workbenches-frontend`（PR #29，基于 `feat/m5b-devicemanager-frontend` 堆叠构建，零触碰 M5b 专有源码文件）
- **改动行为**：
  - 新增纯逻辑状态机模块 [`frontend/src/lib/m5cWorkbenches.ts`](../frontend/src/lib/m5cWorkbenches.ts) 与单元测试 [`frontend/src/lib/m5cWorkbenches.test.ts`](../frontend/src/lib/m5cWorkbenches.test.ts)：
    - `AdaptivePicker` 纯逻辑：第 II 类 3D 滚轮（`computeWheelViewport`：首尾边缘显示 3 项、居中显示 5 项，`stepWheelIndex`）与移动端草稿缓冲状态机（`openMobilePickerDraft` / `updateMobilePickerDraft` / `cancelMobilePickerDraft` / `confirmMobilePickerDraft`，取消回退、确定提交）。
    - Type B 任务完成型进度条状态机（`resolveTaskProgressPresentation`）：`0%–99%` 传输中保持主色蓝，`100%` 未经服务端校验确认时保持主色蓝并标注 `已传输 100% · 正在确认`，仅当服务端返回 `serverConfirmedCompleted: true`（`completed`）时转为翡翠绿 `已完成`。
    - `webdav` 任务表单与目录路由状态机（`createInitialWebdavTaskForm` / `setWebdavDirection` / `setWebdavConnection` / `setWebdavDirectoryPath` / `computeWebdavRouteSummary` / `canSaveWebdavTask`）：切换备份方向动态对调摘要中 `NAS (<路径>)` 与 `<连接名> (<路径>)` 的来源/目的地位置且不清空已选路径；切换远程连接立即清空原连接下的远程目录、更新占位提示并在重选前禁用 `[保存任务]`。
    - `dockerctl` 容器与镜像纯逻辑（`isProtectedDockerContainer` 识别 `miot_central` 受保护系统核心容器、`sortDockerImages` 支持 `最近拉取 / 最早拉取 / 创建时间`、`DOCKER_RESTART_POLICY_OPTIONS` 双行说明选项）。
    - `pcbackup` 跨端防呆纯逻辑（`PC_BACKUP_STEP_1_TITLE = "1 · 选择这台电脑上的源目录"`、`resolvePcBackupSourceStepMode` 桌面端本机目录选取 vs 移动端显示跨设备提示 `请在要备份的电脑上打开桌面客户端，选择源目录`）。
    - `qbittorrent` / `motrix` 下载工作台纯逻辑（`filterDownloadTasks` 四态 1-Tap 筛选 `全部 / 下载中 / 已完成 / 已停止`、`stepSpeedLimitValue` 速率限额步进计算）。
    - `115sync` / `aliyundrivesync` 云盘同步五态状态机（`startVerifyAppId` / `resolveVerifyAppIdFailure` / `resolveVerifyAppIdSuccess` 先验后存机制、`connectCloudSyncAccount` / `getActiveAccountTasks` 按 `accountId` 严格隔离任务、`getCloudLogoutModalPresentation` / `executeCloudLogoutSuccess` 两级退出登录原地互斥切换文案与按钮及 3 类失败恢复动作、`getCloudExceptionPresentation` 三类异常分流）。
  - 新增共享原语 [`frontend/src/components/AdaptivePicker.tsx`](../frontend/src/components/AdaptivePicker.tsx)（桌面端锚定毛玻璃浮层 + 视口底部智能向上翻转、移动端底部抽屉仅顶部单操作栏 `取消 | 标题 | 确定`，严禁底部重复按钮栏）与 [`frontend/src/components/FolderBrowserModal.tsx`](../frontend/src/components/FolderBrowserModal.tsx)（支持嵌套于父级任务弹窗之上、`Escape` 仅关闭最顶层目录弹窗并将焦点精确归还触发按钮）。
  - 新增 7 款 M5c 插件的 HyperGlass 工作台组件与统一宿主：
    - [`frontend/src/workbenches/DockerWorkbench.tsx`](../frontend/src/workbenches/DockerWorkbench.tsx)（`dockerctl`）
    - [`frontend/src/workbenches/PcBackupWorkbench.tsx`](../frontend/src/workbenches/PcBackupWorkbench.tsx)（`pcbackup`）
    - [`frontend/src/workbenches/WebdavWorkbench.tsx`](../frontend/src/workbenches/WebdavWorkbench.tsx)（`webdav`）
    - [`frontend/src/workbenches/DownloadWorkbench.tsx`](../frontend/src/workbenches/DownloadWorkbench.tsx)（覆盖 `qbittorrent` 与 `motrix`）及 Motrix 双主题 CSS 变量桥接样式表 [`adapters/motrix/xiaomi-theme.css`](../adapters/motrix/xiaomi-theme.css)
    - [`frontend/src/workbenches/CloudSyncWorkbench.tsx`](../frontend/src/workbenches/CloudSyncWorkbench.tsx)（覆盖 `115sync` 与 `aliyundrivesync`）
    - [`frontend/src/workbenches/M5cWorkbenchHost.tsx`](../frontend/src/workbenches/M5cWorkbenchHost.tsx) 并在 [`frontend/src/App.tsx`](../frontend/src/App.tsx) 中完成挂载闭环（支持从对应插件卡片打开及 `?workbench=<id>` 单插件直达参数；后续在 PR #30 中已移除跨插件切换栏与市场顶栏快捷预览按钮，严格执行单插件独立视图与「返回插件市场」单层导航约定）。
- **前后端分离与留待后端专项智能体实现的 API 交接清单**：
  - 本次 M5c 严格聚焦前端工作台与状态机闭环；对于需要较大规模新建或改造的后端接口，前端已采用确定性状态契约与优雅降级占位，请后端专项智能体按以下契约对接：
    1. **`115sync` 与 `aliyundrivesync` 后端接口改造**（对照上文“M5 云盘退出登录与重新授权”章节）：
       - **App ID 先验后存接口（建议 `POST /api/app-id/verify`）**：接收候选 `{ appId: string }`，在内存中向对应网盘开放平台发起设备码预校验；仅验证通过后才持久化更新 `app_id` 并清理旧授权会话；若返回 `invalid_app_id`（映射前端 `此 App ID 不可用，请核对后重新输入`）或 `network_error`（映射前端 `暂时无法验证，请重试`），严禁覆盖磁盘已保存的 `savedAppId` 与当前活跃账号会话。
       - **按云盘账号（`account_id`）隔离任务、断点与缓存（`GET /api/status`、`GET /api/tasks`、`POST /api/tasks`）**：任务、增量清单、目录缓存与断点记录必须绑定网盘提供商返回的稳定 `account_id`；切换或新登录账号 B 时严禁返回账号 A 的任务记录。
       - **两级退出登录接口（建议 `POST /api/auth/logout`，请求体 `{ wipeLocalData: boolean }`）**：
         - `wipeLocalData: false`（默认一级退出）：阻止新调度、暂停当前账号排队/运行中任务并持久化断点进度，随后销毁本机登录令牌（保留 `savedAppId`）；若暂停/保存断点失败则返回 `pause_failed`，保留已连接态供前端触发 `[重试]`。
         - `wipeLocalData: true`（二级清理退出）：停止当前账号全部任务，删除该账号的任务记录、断点、目录缓存与未完成临时分片，保留已同步完成的本地/云端文件与 `savedAppId`，并在响应或状态接口中提供已完成目录汇总 `completedPaths: Array<{ side: "NAS" | "CLOUD", path: string }>`；若部分清理未完成则返回 `cleanup_incomplete`，保留恢复上下文供前端触发 `[继续清理]`。
       - **状态异常枚举字段**：在 `GET /api/status` 中区分 `app_id_invalid`（`App ID 已失效`）、`auth_expired`（`授权已失效`）与 `network_unreachable`（`暂时无法连接`）。
    2. **`pcbackup` 本机目录选择桥接与分块确认状态**：
       - 桌面端本机文件夹选取**严禁调用发往远端 NAS 同源的相对路径 `./api/select-folder`**，改为优先调用小米桌面客户端宿主注入的 `window.xiaomiPcBackupBridge.selectFolder()` IPC，次选请求这台电脑本机环回伴侣服务 `POST http://127.0.0.1:19303/api/select-folder`（必须携带请求头 `X-PCBackup-Companion-Token: <本机伴侣配对码>`，且响应必须显式返回 `{ ok: true, path: string, deviceScope: "local_pc" }`；对缺失/未知 `deviceScope`、`deviceScope: "nas"` 或 `401/403` 严格执行 fail-closed 拒绝）；当分块上传达 `100%` 但服务端尚在合并校验时返回 `status: "confirming", serverConfirmedCompleted: false`，校验落盘完成后返回 `status: "completed", serverConfirmedCompleted: true`。
    3. **`webdav`、`dockerctl`、`qbittorrent`、`motrix` 后端安全基线收口**：
       - 对照 [docs/SECURITY_ARCHITECTURE.md](SECURITY_ARCHITECTURE.md) 落实路径规范化与挂载根目录白名单校验、`miot_central` 容器后端拒止停删保护、操作错误原因枚举化返回。
- **运行的验证与结果**：
  - `npm run typecheck && npm run test:unit && npm run build`：TypeScript 类型检查、42 项前端纯逻辑单元测试（6 个测试套件，含新增的 10 项 `m5cWorkbenches.test.ts` 测试）与生产构建全部通过。
  - `python3 -X utf8 -m unittest discover -s tests -v`：40 项单元与集成测试（含 `test_frontend_build_gate.py` 产物哈希一致性门禁）全部通过。
  - Playwright 真实无头浏览器（桌面 `1440×900` 与移动端 `390×844`）端到端验证：逐一验证 `dockerctl`（`miot_central` 受保护禁用启停、第 III 类双行重启策略选择器、第 II 类桌面毛玻璃浮层与移动端 `390×844` 3D 滚轮底部抽屉排序）、`webdav`（新建任务方向切换动态对调来源/目的地、切换远程连接自动清空远程目录并禁用保存、嵌套 `FolderBrowserModal` 按 `Escape` 仅关闭内层目录弹窗且焦点精确归还 `#webdav-select-remote-dir-btn`）、`qbittorrent` / `motrix`（第 I 类分段筛选、`100% · 正在确认` Type B 进度条、`MiB/s` 步进限速器）、`115sync` / `aliyundrivesync`（两级退出弹窗勾选复选框原地互斥替换文案/按钮与已完成路径清单、`#FFFFFF` 纯白静区二维码、次账号 `还没有同步任务` 严格账号隔离、三类异常分流）以及 `pcbackup`（桌面端源目录选择器 vs 移动端 `390×844` 跨设备提示卡片），桌面与移动端 `390px` 视口均零横向溢出（`scrollWidth === innerWidth === 390`），控制台零报错。
- **尚未验证的真机条件**：M5c 工作台静态产物尚未推送至 RP05 真机部署目录及真实云盘开放平台账户下进行实机联调。
- **下一项具体工作**：由后端专项智能体按上文交接契约完成 M5c 后端 API 实现与历史后端代码 [docs/SECURITY_ARCHITECTURE.md](SECURITY_ARCHITECTURE.md) 合规修正。


### 2026-04-12 — M5c 工作台 PR #29 评审意见收口与 #27 合并冲突解决

- **完成内容**：
  - **合并冲突解决（与 PR #27 `feat/m5b-devicemanager-frontend` 对齐）**：将 `origin/feat/m5b-devicemanager-frontend` 最新修订（含 `DeviceManagerRuntimeController` 慢轮询防饥饿、GET/POST 乱序防护与客户端实例标识隔离）合并入 `feat/m5c-workbenches-frontend`，重新编译生成 `hub/web/assets/hub-store.js` 与 `adapters/devicemanager/ui/assets/devicemanager.js` 并通过 `test_frontend_build_gate.py` 产物哈希门禁。
  - **显式运行模式边界（`WorkbenchExecutionMode: "live" | "demo"`，回应评审 [P1] #1）**：
    - 在 [`frontend/src/App.tsx`](../frontend/src/App.tsx) 中修复插件打开分流：非预览态下优先调用宿主注入的 `window.openManagedPlugin` 打开真实受管插件入口；仅在 Hub 预览模式（`isPreview === true`）、显式 `?demo=1` / `?mode=demo` 参数或未注入宿主桥接时进入本地 M5c 工作台宿主。
    - 在 [`frontend/src/workbenches/M5cWorkbenchHost.tsx`](../frontend/src/workbenches/M5cWorkbenchHost.tsx) 与 [`frontend/src/lib/m5cWorkbenches.ts`](../frontend/src/lib/m5cWorkbenches.ts) 中建立 `live`（真实设备模式）与 `demo`（交互演示沙箱）双模式边界：在 `live` 模式下当对应后端写接口尚未就绪或不可达时，所有写操作（App ID 验证保存、扫码登录/退出清理、容器启停/策略变更/镜像拉取/Compose 部署、PC 增量备份任务创建、WebDAV 任务保存、下载任务新增/暂停/完成确认）均明确拒绝在前端伪造成功状态并给出阻断提示；在 `demo` 模式下展示醒目横幅 `交互演示模式 · 非真实 NAS 设备状态`，所有演示流转均带 `[演示模拟]` 前缀，并在云盘二维码下方标注 `演示示意图形 · 非真实开放平台授权二维码`。
  - **云盘退出登录超时恢复语义修复（回应评审 [P1] #2）**：
    - 在 [`frontend/src/lib/m5cWorkbenches.ts`](../frontend/src/lib/m5cWorkbenches.ts) 中新增纯函数 `executeCloudLogoutRecoveryAction`，并在 [`frontend/src/workbenches/CloudSyncWorkbench.tsx`](../frontend/src/workbenches/CloudSyncWorkbench.tsx) 中将恢复按钮 `[data-testid="cloudsync-logout-recovery-action-btn"]` 与主确认按钮解耦：当 `logoutFailure === "timeout_unknown"` 时点击 `[↻ 刷新状态]`（`refresh_status`）仅执行状态对账并关闭超时警告，严格保留当前账号已连接态及该账号下的全部任务记录（即使此前勾选了 `同时清理本机同步记录与缓存` 亦绝不误删任务或强制登出）；仅 `continue_cleanup` 与 `retry_logout` 在对应恢复分支下执行清理或重试退出。
  - **PC 增量备份本机目录桥接防伪造（回应评审 [P1] #3，后续已收口为桌面宿主 IPC / 本机 `127.0.0.1:19303` 环回桥接）**：
    - 在 [`frontend/src/lib/m5cWorkbenches.ts`](../frontend/src/lib/m5cWorkbenches.ts) 中新增 `resolvePcBackupFolderBridgeOutcome`，并在 [`frontend/src/workbenches/PcBackupWorkbench.tsx`](../frontend/src/workbenches/PcBackupWorkbench.tsx) 中将初始 `localPcPath` 置空（`""`）：当本机桥接（`window.xiaomiPcBackupBridge.selectFolder()` 或 `http://127.0.0.1:19303/api/select-folder`）失败、超时、缺少配对令牌或未显式返回 `deviceScope === "local_pc"` 时，前端立即展示桥接错误卡片 `[data-testid="pcbackup-bridge-error"]`，绝不回退填入示例路径 `D:\CreativeWorkspace\2026_Design_Source`，且在未选择有效源目录时保持 `[启动增量备份任务]` 按钮禁用；仅在 `demo` 沙箱模式下提供显式按钮 `[填充演示源目录（仅沙箱演练）]`。
  - **Type B 任务完成型进度条单一权威判据收口（回应评审 [P2] #4）**：
    - 修正 [`frontend/src/lib/m5cWorkbenches.ts`](../frontend/src/lib/m5cWorkbenches.ts) 中 `resolveTaskProgressPresentation`：移除 `|| status === "completed"` 短路条件，仅当 `serverConfirmedCompleted === true` 且 `percent >= 100` 时才返回翡翠绿 `tone: "success"` 与 `已完成`；即便传入 `status === "completed"` 但 `serverConfirmedCompleted === false`，仍严格保持科技蓝 `已传输 100% · 正在确认`。同时在 `DownloadWorkbench.tsx` 的 `live` 模式下隐藏前端伪造确认按钮。
  - **下载链接任务名容错解码（回应评审 [P2] #5）**：
    - 在 [`frontend/src/lib/m5cWorkbenches.ts`](../frontend/src/lib/m5cWorkbenches.ts) 中新增 `safeDecodeUriComponent` 与 `inferDownloadTaskName` 并在 [`frontend/src/workbenches/DownloadWorkbench.tsx`](../frontend/src/workbenches/DownloadWorkbench.tsx) 中替换裸 `decodeURIComponent`：对含裸 `%`（如 `https://example.org/100%-complete.zip`）或截断 UTF-8 序列（如 `%E0%A4%A`）的链接安全回退保留原字符并正常解码其余合法百分号序列，彻底消除 `URIError` 崩溃。
  - **全量弹窗与移动端底部抽屉的键盘 `Escape` 栈式关闭及焦点环管理（回应评审 [P2] #6）**：
    - 新增 [`frontend/src/components/useModalKeyboardFocus.ts`](../frontend/src/components/useModalKeyboardFocus.ts) 并在 `CloudSyncWorkbench`、`WebdavWorkbench`、`DownloadWorkbench`、`DockerWorkbench`、`FolderBrowserModal` 与 `AdaptivePicker` 移动端底部抽屉中统一接入：基于 `pushTransientModalLayer` / `isTopTransientModalLayer` 维护全局瞬态浮层栈，按 `Escape` 仅关闭当前最顶层弹窗/抽屉（如先关闭内层 `FolderBrowserModal` 并将焦点归还 `#webdav-select-nas-dir-btn` / `#download-choose-folder-btn`，再次按 `Escape` 才关闭外层任务弹窗并归还触发按钮焦点），同时提供初始焦点进入与 `Tab` / `Shift+Tab` 焦点环锁定。
- **运行的验证与结果**：
  - `npm run typecheck && npm run test:unit && npm run build`：TypeScript 零错误，47 项前端单元测试（6 个测试套件，含针对上述 6 项评审意见新增的专项回归断言）与生产构建全部通过。
  - `python3 -X utf8 -m unittest discover -s tests -v`：41 项 Python 单元与集成测试（含 `test_frontend_build_gate.py` 产物哈希门禁）全部通过。
  - Playwright 真实浏览器（`1440×900` 桌面端与 `390×844` 移动端）回归验证：逐一实测 `pcbackup` 桥接失败零伪造路径且禁用提交、`115sync` 超时态点击 `↻ 刷新状态` 保持已连接且 4 条任务完整保留、`qbittorrent` 输入 `https://example.org/100%-complete.zip` 正常创建 `100%-complete.zip` 任务、`webdav` 与 `qbittorrent` 双层嵌套弹窗连续按 `Escape` 逐层关闭且焦点精确归还触发按钮、移动端 `390×844` `AdaptivePicker` 底部抽屉 `Escape` 关闭，控制台零未捕获异常。


### 2026-04-12 — M5c 工作台 PR #29 第二轮复审（A–E）收口与架构交付边界说明

- **完成内容**：
  - **`[P1]` A. 真实设备模式 (`live`) 零演示种子数据与 `demo ↔ live` 状态严格隔离**：
    - `createInitialCloudSyncState(providerId, executionMode)` 在 `executionMode === "live"` 时返回纯净的 `phase: "unconfigured"` 初始态（`savedAppId: ""`、`activeAccount: null`、`knownAccounts: {}`、`tasksByAccountId: {}`），绝不渲染模拟已连接账号、虚构容量或伪完成任务。
    - `DockerWorkbench`、`DownloadWorkbench`、`WebdavWorkbench` 与 `PcBackupWorkbench` 在 `live` 模式下均初始化为空列表并展示真实空态提示（`*-live-empty-state`），仅在 `demo` 模式下加载演练种子数据。
    - `M5cWorkbenchHost` 对所有子工作台按 `${pluginId}-${executionMode}` 绑定 React `key` 并在各工作台内监听 `executionMode` 切换重置状态，杜绝 `demo → live` 切换时残留演示状态。
  - **`[P1]` B. 收口全量可变控件与故障演练触发器的 `live / demo` 门禁**：
    - `WebdavWorkbench` 的「启用 HTTPS 加密访问」与「家庭访客只读沙箱权限」开关、`DownloadWorkbench` 的全局下载/上传限速 `-/+` 步进器以及 `FolderBrowserModal` 的「新建子目录」（`resolveCreateSubfolderAttempt`）在 `live` 模式下均接入统一门禁 `formatWorkbenchMutationFeedback`，未连接后端接口时拒绝在前端假生效并展示明确告警。
    - `CloudSyncWorkbench` 的 3 项状态巡检演练按钮、App ID 错误模拟按钮、二维码过期模拟按钮及退出弹窗的 3 项异常恢复演练按钮均严格限定在 `executionMode === "demo"` 下渲染与触发。
  - **`[P2]` C. `timeout_unknown → ↻ 刷新状态` 三态对账语义（禁止将“未确认已退出”伪装为“已确认仍在线”）**：
    - 在 `executeCloudLogoutRecoveryAction` 中引入 `CloudLogoutReconciliationStatus`（`"confirmed_connected" | "confirmed_logged_out" | "unavailable"`）：`live` 模式下当状态查询接口不可达/无回执时默认走 `"unavailable"`，返回 `outcome: "reconciliation_unavailable"`，**保留 `logoutFailure: "timeout_unknown"` 与本地任务记录不变**，并明确提示“账号状态查询接口不可达，尚未核实服务端是否已完成退出”；仅在收到服务端权威回执或处于 `demo` 沙箱时才解除超时未知态。
  - **`[P2]` D. 显式 `?demo=1` / `?mode=demo` 在宿主桥接存在时的打开优先级**：
    - 在 `frontend/src/lib/m5cWorkbenches.ts` 中新增 `isExplicitDemoSearch` 与 `resolvePluginOpenRoute` 并接入 `frontend/src/App.tsx` 的 `handleOpenPlugin`：当 URL 显式携带 `?demo=1`、`?demo=true` 或 `?mode=demo` 时，即便宿主环境存在 `window.openManagedPlugin`，点击 M5c 插件卡片也优先进入 Hub 内 M5c 演示沙箱；并补充 `hasHostBridge × isPreview × demo/live` 全矩阵单元测试。
  - **`[P2/后端交接]` E. PC 增量备份本机目录选择桥接的目标 Origin 与设备归属契约**：
    - 前端在 `resolvePcBackupFolderBridgeTarget` 中移除发往 NAS 同源的相对路径 `./api/select-folder`，改为优先调用桌面客户端 WebView 注入的 `window.xiaomiPcBackupBridge.selectFolder()` IPC，次选请求用户电脑本机环回地址 `http://127.0.0.1:19303/api/select-folder`（Chromium 将 `http://127.0.0.1` 视为 Secure Context），并在 `resolvePcBackupFolderBridgeOutcome` 中校验 `deviceScope !== "nas"`，从源头杜绝向远端 NAS origin 发起“选本机目录”请求。
    - **桌面伴侣桥接交接契约（含 CORS `OPTIONS` 预检与 PNA 响应头规范，回应 F2）**：
      - PC 桌面伴侣进程仅绑定本机环回 `127.0.0.1:19303`（校验 `Host: 127.0.0.1:19303`）；
      - 由于跨源请求携带自定义头 `X-PCBackup-Companion-Token`，浏览器会先发起 `OPTIONS /api/select-folder` 预检请求。伴侣端处理 `OPTIONS` 预检时**不要求携带业务配对令牌**，在校验 `Origin` 属于受信任 NAS 局域网/管理端白名单后，必须返回：
        - `Access-Control-Allow-Origin: <经白名单校验的调用方 Origin>`（禁止使用 `*`，并附带 `Vary: Origin, Access-Control-Request-Headers, Access-Control-Request-Private-Network`）
        - `Access-Control-Allow-Methods: POST, OPTIONS`
        - `Access-Control-Allow-Headers: X-PCBackup-Companion-Token, Accept, Content-Type`
        - `Access-Control-Allow-Private-Network: true`（响应 Chromium PNA 预检 `Access-Control-Request-Private-Network: true`）
      - 实际 `POST /api/select-folder` 请求阶段同时强校验 `Origin` 白名单、`Host: 127.0.0.1:19303` 与请求头 `X-PCBackup-Companion-Token`：
        - **正式 `POST` 响应同样必须携带 CORS 响应头（回应 F2a）**：凡 `Origin` 命中受信任白名单的正式 `POST` 响应（无论 `200 OK` 成功响应还是 Token 校验失败的 `401/403` 响应），均必须与 `OPTIONS` 预检保持一致，回显 `Access-Control-Allow-Origin: <经白名单校验的调用方 Origin>` 并设置 `Vary: Origin`，确保浏览器 CORS 引挚允许前端 `fetch()` 读取状态码（如精准识别 `401/403` 配对码错误）与 JSON 响应体 `{ "ok": true, "path": "<PC 本地绝对路径>", "deviceScope": "local_pc" }`；对未命中白名单的非法 `Origin` 则直接拒绝且不返回 `Access-Control-Allow-Origin`；
        - NAS 端 `pcbackup` 服务不得实现或代理 `/api/select-folder`。
  - **PR #29 阶段交付定义与后续每插件独立静态资源闭包切换清单（回应补充架构审查）**：
    - **当前阶段边界**：目前 `scripts/build_catalog.py` 中仅 `devicemanager`（M5b）属于 `LOCAL_PLUGIN_IDS`（从 `adapters/devicemanager/ui/` 打包）；其余 7 款 M5c 插件（`MINAS_PLUGIN_IDS` 与 `MARKET_PLUGIN_IDS`）在后端契约完成前仍由 `scripts/build_catalog.py` 从 `upstreams.lock.json` 锁定的外部上游仓库提取原 `ui/` 与 CGI 运行时打包，并通过 `.github/workflows/ci.yml` 的离线目录构建与恢复门禁。因此 PR #29 定位为 **M5c 声明式工作台组件、纯函数状态机与共享原语（`AdaptivePicker`、`FolderBrowserModal`）前端切片**（挂载于 Hub 工作台宿主）。
    - **后续前后端合流与每插件独立包闭包验收事项**：待 M5c 后端专项完成上述各插件 API 后，依次为 7 款插件在 `vite.config.mts` 中配置独立构建入口输出至 `adapters/<id>/ui/`，将 `adapters/<id>/spec.json` 切换为本地静态闭包，更新 `test_frontend_build_gate.py` 与 `.bundle.zip` 离线安装恢复断言，并评估将 M5c 专有 CSS 从 `adapters/devicemanager/ui/styles.css` 拆分按入口按需加载。

### 2026-04-12 — M5c 工作台 PR #29 第三轮复审（A1/A2/E1/E2/E3）收口与第一方全量重写架构定位

- **完成内容**：
  - **`[P1]` A1. `DockerWorkbench` 真实设备模式 (`live`) 状态隔离、Bento 概览去伪造与组件级 SSR 渲染回归测试**：
    - 修复 [`frontend/src/workbenches/DockerWorkbench.tsx`](../frontend/src/workbenches/DockerWorkbench.tsx) 的 `containers` 与 `images` 初始 `useState` 及 `useEffect`：仅当 `executionMode === "demo"` 时加载 `SEED_CONTAINERS` 与 `SEED_IMAGES`；`live` 模式下严格初始化为空数组 `[]`。
    - 修复 `DockerWorkbench` 顶部 4 张 Bento 概览卡：在 `live` 模式下（尚未接入 Docker Engine 查询接口前），将运行中容器、受保护核心容器、本地镜像占用与 Compose 编排栈统一展示为 `待连接` 与未核实说明，不再显示硬编码 `2.47 GB` 或 `2 栈 · 3 网络`。
    - 在 [`frontend/src/lib/m5cWorkbenches.test.ts`](../frontend/src/lib/m5cWorkbenches.test.ts) 中新增基于 `renderToStaticMarkup` 的组件级渲染测试，直接断言 `<DockerWorkbench executionMode="live" />` 实际渲染 DOM 不含任何种子容器或伪造统计。
  - **`[P2]` A2. `DownloadWorkbench` 与 `WebdavWorkbench` 未核实配置状态显式标注与远程预设连接隔离**：
    - `DownloadWorkbench` 在 `live` 模式下将全局下载/上传限速显示为 `未读取`（而非未从服务端读取的本地常量 `80/20 MiB/s` 或 `120/30 MiB/s`）。
    - `WebdavWorkbench` 在 `live` 模式下为「启用 HTTPS 加密访问」与「家庭访客只读沙箱权限」开关显式渲染 `未读取 · 待连接` 徽标与说明；同时将新建任务弹窗的可用远程连接列表在 `live` 下收口为空列表 `[]`（不再把 `SEED_WEBDAV_CONNECTIONS` 中的 `家庭备份盘` / `工作盘` / `异地灾备节点` 暴露为真实设备连接选项），并在 `m5cWorkbenches.test.ts` 中补充对应的组件级 SSR 渲染测试。
  - **`[P2]` E1 & E2. `pcbackup` 本机目录桥接 `deviceScope === "local_pc"` 严格 fail-closed 校验与 `X-PCBackup-Companion-Token` 配对鉴权契约**：
    - 在 [`frontend/src/lib/m5cWorkbenches.ts`](../frontend/src/lib/m5cWorkbenches.ts) 中收紧 `resolvePcBackupFolderBridgeOutcome`：仅当响应显式满足 `deviceScope === "local_pc"` 时才允许采用返回路径；任何缺失（`undefined`/`null`/`""`）、未知值或 `"nas"` 均按 fail-closed 拒绝并返回明确错误提示。同步移除 `PcBackupWorkbench.tsx` 对桌面宿主 IPC 响应的 `local_pc` 默认兜底。
    - 完整定义并实现浏览器环回桥接配对令牌契约：新增 `PC_BACKUP_COMPANION_TOKEN_HEADER`（`X-PCBackup-Companion-Token`）、`resolvePcBackupCompanionToken`（按手动输入配对码 → `window.__PCBACKUP_COMPANION_TOKEN__` → `<meta name="pcbackup-companion-token">` 优先级解析）与 `buildPcBackupCompanionRequestHeaders`；在 `PcBackupWorkbench.tsx` 第一步提供配对码输入框（桌面客户端 IPC 免填，浏览器访问时必填），未提供配对码或收到伴侣服务 `401/403` 时直接阻断并提示，杜绝裸调 `127.0.0.1:19303`。
  - **`[P2]` E3. 文档交接契约前后统一与第一方插件全量重写架构记录（对齐仓库所有者指令 `#issuecomment-6756436081`）**：
    - 统一修订本文档历史交接章节与 [`docs/UI_UX_DESIGN.md`](UI_UX_DESIGN.md) 中的 `pcbackup` 目录选择桥接描述，消除旧 `./api/select-folder` 表述冲突。
    - **第一方全量重写定位与统一导航层级（Owner 架构决策）**：
      1. 鉴于外部上游开发者未就开源协议授权作出回应，本仓库对全部 7 款业务插件（`dockerctl`、`pcbackup`、`motrix`、`webdav`、`qbittorrent`、`115sync`、`aliyundrivesync`）采取**本仓库第一方独立原创重写（First-Party Original Rewrite）**策略：外部上游仅作为功能与用户需求参考，前后端代码、UI 资源与配置模板均由本仓库独立原创编写，并在重写过程中修复上游已知缺陷、交互短板与缺失能力。
      2. **标准启动与返回层级**：用户体验链路统一为 **`小米官方插件市场 / 局域网入口 → 本仓库插件市场 (hub/web/) → 各类第一方插件工作台`**，并在各插件工作台顶栏提供显式的 **`[← 返回插件市场]`** 上一层导航入口。

### 2026-04-12 — M5c 工作台 PR #29 第四轮复审（F1/F2）收口与版本兼容性边界约定

- **完成内容**：
  - **`[P2]` F1. `DockerWorkbench` 真实设备模式 (`live`) 三态容器列表语义区分（未获取快照 vs 服务端确认零容器 vs 非空列表）**：
    - 在 [`frontend/src/lib/m5cWorkbenches.ts`](../frontend/src/lib/m5cWorkbenches.ts) 中新增 `resolveDockerContainersEmptyState(executionMode, liveSnapshotLoaded)` 并在 [`frontend/src/workbenches/DockerWorkbench.tsx`](../frontend/src/workbenches/DockerWorkbench.tsx) 中接入：
      - 当 `!liveSnapshotLoaded`（尚未获取到守护进程快照）时，渲染 `data-testid="docker-live-empty-state"`（`尚未获取到真实 Docker 守护进程容器快照…`），顶部 Bento 显示 `待连接`；
      - 当 `liveSnapshotLoaded && containers.length === 0`（服务端已成功返回 `{ containers: [] }` 空列表）时，渲染 `data-testid="docker-live-verified-empty-containers"`（`已连接 Docker 守护进程 · 当前暂无容器实例（0 个容器）。`），与顶部 Bento 的 `0 / 0` 精确对齐；
    - 在 [`frontend/src/lib/m5cWorkbenches.test.ts`](../frontend/src/lib/m5cWorkbenches.test.ts) 中新增对 `initialLiveSnapshot={{ containers: [] }}` 的组件级 SSR 渲染断言。
  - **`[P2]` F2. PC 伴侣环回接口 CORS `OPTIONS` 预检与 `Access-Control-Allow-Headers` 交接规范补齐**：
    - 在上文 PC 桌面伴侣交接章节中完整明确了 `OPTIONS /api/select-folder` 预检响应头（`Access-Control-Allow-Origin`、`Vary`、`Access-Control-Allow-Methods: POST, OPTIONS`、`Access-Control-Allow-Headers: X-PCBackup-Companion-Token, Accept, Content-Type`、`Access-Control-Allow-Private-Network: true`）与预检免业务 Token、正式 `POST` 强校验 Token/Origin/Host 的分阶段契约。
  - **兼容性与数据迁移边界全局工程约定（对齐仓库所有者指令 `#issuecomment-6757097230`）**：
    1. **不考虑对外部上游插件的任何版本兼容或旧数据迁移**：本仓库第一方插件为独立原创重写，上游仓库仅作功能参考，与上游任何现有版本之间均不存在升降级关系，后续开发无需考虑上游旧配置、旧任务或旧断点的兼容迁移。
    2. **首发正式 `release` / `pre-release` 前不考虑中间态兼容与迁移（正式发布后实行单跳逐版本升级约束）**：当前仓库处于私有开发阶段，未完备代码不会部署至真机自用或对外分发；在发布首个正式 `release` / `pre-release` 前无需考虑任何中间状态的数据迁移。后续发布正式版本后，仅需维护**自紧邻的上一个正式 `release` / `pre-release` 起**的兼容性与迁移流程（更新器与发行说明将明确要求用户按正式版本逐版升级或仅允许从指定的紧邻前序版本升级，不支持跨多版本跳级），绝不为开发过程中的中间提交编写迁移逻辑。

### 2026-04-12 — M5c 工作台 PR #29 第五轮复审（F2a）收口与逐版本升级策略补充

- **完成内容**：
  - **`[P2]` F2a. PC 伴侣环回接口正式 `POST` 响应（含 `2xx` 与 `401/403`）CORS `Access-Control-Allow-Origin` 回显契约补齐**：
    - 在上文 PC 桌面伴侣交接章节中明确：不仅 `OPTIONS` 预检需要返回 `Access-Control-Allow-Origin: <经白名单校验的调用方 Origin>` 与 `Vary: Origin`，所有来自白名单 `Origin` 的正式 `POST /api/select-folder` 响应（含 `2xx` 成功及 Token 校验失败的 `401/403` 错误响应）同样必须回显匹配的 `Access-Control-Allow-Origin` 与 `Vary: Origin`，确保浏览器允许前端读取 `res.status`（区分 `401/403` 配对码拒绝与网络不可达）及响应 JSON；非白名单 `Origin` 一律不返回 ACAO 头并直接拒绝。
  - **发布后单跳逐版本升级边界补充**：
    - 在兼容性与数据迁移边界约定中补充明确：正式发布后仅支持从紧邻的上一个 `release` / `pre-release` 逐版本升级，更新器与文档明确约束不允许跨多个已发布版本跳级升级。

### M5c 第一方后端契约全量落地与存量后端零信任安全基线收口（2026-11-15）

- **分支 / PR**：`feat/m5-backend-closure-and-security`（PR #30）
- **改动行为**：
  1. **零信任安全原语与存量后端加固（[`hub/security.py`](../hub/security.py)、[`hub/installer.py`](../hub/installer.py)、[`hub/server.py`](../hub/server.py)、[`hub/native_entry.py`](../hub/native_entry.py)、[`docs/SECURITY_AUDIT_GAP_LIST.md`](SECURITY_AUDIT_GAP_LIST.md)）**：
     - 交付描述符级常规文件校验读取（`O_NOFOLLOW` + `fstat` 核验 `S_ISREG`、`st_nlink == 1` 与 inode 一致性）、`O_CREAT | O_EXCL | O_NOFOLLOW` + `fsync` 的 `0600` 原子持久化、机主外挂数据池沙箱 `DataPoolSandbox`（严格锚定 `/nas/pool0/<owner>/data` 常规业务数据树，在路径解析前逐级对 `<pool_mount>`、`<owner>` 与 `data` 原始组件执行 `os.lstat` 阻断根组件符号链接跳转，提供上传源专用 `require_existing_host_dir` 校验目录真实存在且可读而不自动新建空目录，拒绝枚举/挂载/写入固件双盘 RAID1 动态备份目录 `/nas/pool0/<owner>/bak` 并返回 `403 FIRMWARE_BACKUP_DIR_DENIED`，不硬编码任何个人文件夹亦不在只读查询时自动建目录；全部业务后端统一启用 `require_ready=True` 及生产 `/nas/pool0` 挂载点核验，未就绪时返回 `503 DATA_POOL_NOT_READY` 而不污染底层未挂载根文件系统，拦截 `..`、符号链接逃逸及宿主机系统分区访问）、对端绑定的单调时钟滑动窗口登录限流 `LoginRateLimiter`（局域网直连 `trusted_proxy=False` 时强制绑定真实 TCP 对端地址，忽略客户端自报 `X-Real-IP`）、有界且 `0600` 落盘的 `BoundedRevocationStore`、只读零权重的分级加权风控 `GraduatedRiskController`（常规突发触发短时 `429` 自动冷却；高危跨源并发破坏落盘 `0600` `risk-freeze.json` 熔断写操作并保持只读遥测运行），以及遵循类 UAC 原则的 `LanAuthManager`（领域分离 HMAC 会话签名密钥 vs 200,000 轮 `PBKDF2-HMAC-SHA256` 口令 + 可选 RFC 6238 TOTP 动态码）。
     - 在 [`hub/installer.py`](../hub/installer.py) 中分配独立于 `state/*.json` 安装记录扫描的 `security_state_dir`（`/data/plugin/plugin-hub/security`）持久化 Hub 自定义口令、TOTP、会话吊销与风控熔断状态；当已存在的 `lan-auth.json`、`revoked-tokens.json` 或 `risk-freeze.json` 截断、损坏、权限不合规或缺少必填 schema 键时一律严格 fail-closed，杜绝重启或配置损坏时静默回退初始口令、关闭 MFA 或丢失风控/吊销状态。
     - 加固 [`hub/server.py`](../hub/server.py)、[`hub/native_entry.py`](../hub/native_entry.py) 与 [`adapters/devicemanager/runtime/server.py`](../adapters/devicemanager/runtime/server.py)：生产态伴随 TCP 监听启用 `health_only=True` 硬隔离，会话令牌绑定签发入口通道（`app_proxy` vs `lan_direct`），原生网关与后端双重校验 `POST` 请求 `Sec-Fetch-Site` 与 `Origin`/`Host` 同源匹配、透传客户端源头及 `X-CSRF-Token` 与 JSON `allowed_keys` 白名单，脱敏 `500` 错误响应；移除 [`adapters/pcbackup/xiaomi-pcbackup.conf`](../adapters/pcbackup/xiaomi-pcbackup.conf) 中的通配 `Access-Control-Allow-Origin "*"`；扩展 [`hub/native_entry.py`](../hub/native_entry.py) `MANAGED_APP_BRIDGES` 支持全部 8 款受管插件的独立 Unix Socket / 会话头桥接、已认证大请求路由体积上限（含 `pcbackup` 清单/分片与 `('dockerctl', '/api/compose/up'): 128 KiB`）、业务查询参数白名单透传（过滤固件 `token`），并统一按已安装清单严格布尔字段 `firstPartySocketBridge === True` 启用 socket 桥接（消除任何硬编码 `devicemanager` 特权，[`scripts/build_catalog.py`](../scripts/build_catalog.py) 强制校验布尔类型），在 [`hub/installer.py`](../hub/installer.py) 中同步部署 `hub/services/`。
  2. **第一方 `115sync` 与 `aliyundrivesync` 云盘同步后端（[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)、[`adapters/115sync/runtime/server.py`](../adapters/115sync/runtime/server.py)、[`adapters/aliyundrivesync/runtime/server.py`](../adapters/aliyundrivesync/runtime/server.py)）**：
     - 实现 App ID 内存态官方设备授权流先验后存，在 `0600` `pendingQr` 中安全持久化 PKCE `codeVerifier`（绝不向前端回显，扫码完成或过期即擦除，保障服务重启后扫码换牌不断裂），并对无锁远端扫码轮询与健康探针绑定 `(sessionEpoch, savedAppId, qrCodeToken)` 一致性复核；115 扫码授权完整对接 `POST passportapi.115.com/open/authDeviceCode`（保留 `time`、`sign` 与 PKCE `codeVerifier`）→ `GET qrcodeapi.115.com/get/status/`（`status=0/1` 等待、`status=2` 换牌、`40199002` / 负状态过期）→ `POST /open/deviceCodeToToken` 严格信封校验；两家云盘按账号互斥锁串行化执行 `refreshToken` 续期并校验令牌版本，严格区分刷新接口临时网络故障（归类为 `network_unreachable` 并保留周期调度自动重试与恢复清理）与云端明确拒绝刷新令牌（`auth_expired`），防止单次旋转 `refresh_token` 并发竞争或断网误锁死周期任务。
     - 对接真实官方开放平台传输协议与控制面 HTTP 200 业务错误 fail-closed 校验，上传任务在创建、预检及枚举全链路强制核实 NAS 源目录存在且可读（源目录在预检前或预检后被移走时一律抛出 `SOURCE_DIR_MISSING` / `SOURCE_DIR_UNREADABLE` 并保留断点暂停，绝不重建空目录或伪报 `0 B` 完成；传输中途本地文件变动或 `OSError` 自动保存断点转入 `paused` 并对周期任务置 `retryOnSchedule=True`），同时在 CDN 下载字节流上按预期字节长度 + SHA-1 完整性校验落盘（允许正常下载含 `code`/`message` 键的合法 `.json` 文件）；下载断点恢复跳过本地已完成文件前强制以 `O_NOFOLLOW` + 64 KiB 流式 SHA-1（无摘要场景回退核验 `nasStat`）复核文件内容，发现等长覆写或损坏立即重下；下载 `.part` 临时文件统一附加相对路径 SHA-1 摘要后缀并强制校验分片账本身份匹配才允许 `Range` 续传；跨轮次已提交上传清单（`manifests/`）与跳过判据绑定远端目录 ID（`targetRootId` / `parentDirId`）及 `remoteFileId`，在跳过前按父目录批量构建 `by_fid` 与 `by_name` 双索引核实远端文件真实存在与大小/摘要一致（兼容云端 `auto_rename` 自动改名不重复上传，同时远端单文件被删或同名目录重建均自动触发补传）；上传文件枚举严格排除插件内部暂存区；外挂池暂未挂载（`DATA_POOL_NOT_READY`）、云端凭据恢复或带断点退出重登后统一保留周期任务 `retryOnSchedule` 自动续传（不干扰用户手动暂停）；服务重启时自动将中断的 `transferring`/`confirming` 任务归一为带断点的可恢复状态并允许到期调度续传；退出接口严格校验 `wipeLocalData` 的 JSON 布尔类型（非布尔值如 `"false"` 返回 `400 INVALID_BOOLEAN` 并完整保留账号、任务与断点）。
  3. **第一方 `pcbackup` NAS 增量引擎与 PC 本机环回伴随服务（[`hub/services/pcbackup_service.py`](../hub/services/pcbackup_service.py)、[`hub/services/pcbackup_companion.py`](../hub/services/pcbackup_companion.py)、[`adapters/pcbackup/runtime/server.py`](../adapters/pcbackup/runtime/server.py)）**：
     - NAS 端显式禁止 `/api/select-folder`（返回 `403 NAS_SELECT_FOLDER_FORBIDDEN` 与 `deviceScope: "nas"`），强制校验外挂数据池挂载就绪（未就绪返回 `503 DATA_POOL_NOT_READY` 保留待执行状态），将分片 `.part` 暂存隔离在用户业务树之外的 `<pool_mount>/.xiaomi-plugin-hub-staging/<owner>/pcbackup/<session_id>`（绝不占用 `/data` 插件分区，也不会被云同步枚举为用户文件；清理与孤儿回收前通过 `DataPoolSandbox.verify_existing_pool_staging_dir` 逐级对暂存父目录链执行 `os.lstat` 防符号链接跳转，数据池离线或异常期间保留 `pendingStagingCleanup` 并在恢复后安全回收残留 `.part`），并基于 `data_root` 下解析后的规范宿主路径拦截跨任务目录重叠（`409 TARGET_PATH_CONFLICT`）；在 `plan` 与 `commit` 双阶段结合 `nasStat` 文件身份指纹与 64 KiB 流式 SHA-256 复核 `unchanged` 文件在 NAS 磁盘上的真实内容（缺失、长度变化或等长改写均触发补传或返回 `409 TARGET_DRIFT_DETECTED`）；将提交期恢复日志（`commitStarted`、`commitGeneration`、`deletePlan`、`archivedDeletes`、`publishedFiles`）从 `-plan.json` 拆分为独立 `sessions/<sid>-commit.json`（上限 `32 MiB`，支持旧 `-plan.json` 自动迁移，预写入失败时保持内存 `commitStarted` 未冻结，并对墓碑记录及孤立会话/清单文件执行 `stat` 身份校验与重启扫除），在单文件原子替换完成后立即消费对应 `.part`（含中途 `ENOSPC` / 重启后的 `_reconcile_interrupted_commit_locked` 独立落盘自愈对账：仅对已消费 `.part` 且通过 SHA-256 校验的文件认领进 `committed`，绝不把旧版本 `nasStat` 用于等长大文件更新快速路径，亦绝不重复归档覆盖已生成的 `.del` 墓碑或误认领未发布路径上的外部同名文件，使原会话重试与重新生成增量计划均能安全恢复）；为 `list_jobs`、`create_job`、`plan_incremental_sync`、`upload_chunk`、`commit_incremental_sync` 与 `mutate_job` 全链路补齐持久化失败内存/磁盘回滚及持久化后再清理的事务顺序；实现基于任务 `manifestGeneration` 与 `supersededSessionIds` 的过期会话围栏（`409 STALE_BACKUP_SESSION`）、暂停态全链路拦截（`409 JOB_PAUSED` 同时保留断点）、按任务持久化追踪文件墓碑与目录墓碑路径及 `stat` 身份指纹（`manifests/<job_id>-tombstones.json`，先检查软链再计算相对路径，仅覆写或清理身份指纹匹配的本任务墓碑）、仅允许基于本任务已提交历史清单及受管墓碑集合的合法常规文件与目录互转（遇到 NAS 原有未认领独立文件或独立目录一律返回 `409 PATH_TYPE_CONFLICT` 保留原位，继续严禁符号链接），以及流式 SHA-256 校验与原子替换确认（`confirming -> completed`）。
     - PC 桌面环回伴随服务严格绑定 `127.0.0.1:19303`，校验 `Host` 防 DNS 重绑定与受信任 NAS `Origin` 白名单（禁用 `*`），完整落地 F2 `OPTIONS /api/select-folder` 免业务令牌预检（含 PNA `Access-Control-Allow-Private-Network: true` 与 `Access-Control-Allow-Headers`）及 F2a 正式 `POST` 在 `200 OK` 与 `401/403` 配对码拒绝响应上一致回显精确 `Access-Control-Allow-Origin` 与 `deviceScope: "local_pc"`。
  4. **第一方 `dockerctl`、`webdav`、`qbittorrent` 与 `motrix` 零信任业务后端（[`hub/services/dockerctl_service.py`](../hub/services/dockerctl_service.py)、[`hub/services/webdav_service.py`](../hub/services/webdav_service.py)、[`hub/services/download_service.py`](../hub/services/download_service.py) 及各 `adapters/*/runtime/server.py`）**：
     - `dockerctl`：全链路参数数组执行（`shell=False`），按编排栈名称互斥串行化 `deploy_compose_stack`（防止同一栈并发部署中途互相覆盖 `compose.yaml`），通过 `docker ps -a --no-trunc` 全量容器 ID / 前缀 / 名称映射统一拦截对 `miot_central` 的停止、删除与自动重启策略关闭/降级（`PROTECTED_CONTAINER`）；使用严格 AST 解析器审计上限 128 KiB 的 Compose JSON/缩进 YAML（兼容块级空键映射），拦截未转义 `$VAR`/`${...}` 变量插值、非字面量能力/安全选项，禁止顶层 `volumes`/`networks` 使用 `external` 或自定义全局 `name`，将命名卷重写为栈级 `xmhub_<stack>_<vol>` 附加归属 label 并通过 `docker volume inspect` 阻断接管既有非受管卷。
     - `webdav`：持久化 HTTPS（5006）与访客只读沙箱开关，独立 `0600` 凭据库零明文回显连接口令并将已保存密码绑定远端 `(scheme, host, port)` 源（修改远端源或用户名且密码留空时返回 `400 CREDENTIALS_REENTRY_REQUIRED`），上传方向强制校验 NAS 源目录存在且可读（改名或移除后拒绝建空目录并明确报错），阻断回环/云元数据及 IPv4-in-IPv6 映射、`%` Zone ID、非十进制四段式简写/八进制/十六进制 IPv4 字面量 SSRF，通过环境变量向 `rclone` 传递混淆口令；同步任务统一转为后台异步执行（`202 Accepted` + 持久化 `status="running"` 与 `409 TASK_ALREADY_RUNNING` 并发/删除互斥），为设置、连接/凭据、任务增删及后台执行器/调度器线程启动与结束全链路补齐 `_persist_locked()` 异常状态回滚与 `nextRunAt` 退避防自旋，并使用基于 JSON 统计进度的无进展停滞看门狗替代固定 300s 总时长硬截断。
     - `qbittorrent` / `motrix`：对接真实本机环回 `MotrixServerRpcDriver`（Motrix v2 HTTP Server RPC + `Authorization: Bearer <operatorToken>`，探活端口隔离在 `18123`）与 `QbittorrentWebApiDriver`（Web API v2，支持 `16 MiB` 有界大清单 JSON 响应读取与结构化 `ENGINE_RESPONSE_TOO_LARGE` / `ENGINE_RPC_ERROR` 校验，过滤 `priority == 0` 未选中文件以支持选择性下载完成确认，精准区分建连前网络拒绝 / HTTP 4xx-5xx / `Fails.` 明确拒绝与接单后超时等模糊故障：`add_rejected` 立即清理 `pendingSubmissions` 而不写入无效 `cancelledPending`；提交引擎前先行持久化 `pendingSubmissions` 关联标签，非明确拒单故障自动归入 `cancelledPending`；普通删除与延迟删除共用同一套活跃 `pending-tag:*` 兄弟任务保护判定，在其它待解析任务完成绑定前推迟底层引擎删除以防双标签错时解析误删活跃下载，且 `create_task` 前置检查取消队列满并返回可重试 `409 CANCEL_QUEUE_FULL`）；支持含显式 `0 B` 占位文件的合法多文件清单落盘校验（继续强制总大小 `> 0 B` 且每项常规文件在盘一致）；在提交底层引擎前预检状态文件容量余量，并在建账、限速、进度更新、任务操作、后台对账及完成态落盘失败时严格回滚内存状态（且在 `deleteWithFiles=True` 查清单遇到引擎不可达时提前中止而不提前删种）；对账循环在首个 `ENGINE_UNAVAILABLE` / `ENGINE_UNCONFIGURED` 上立即熔断短路以防全队列超时阻塞；拦截重复活跃磁力链 infohash（Hex / Base32）与重复引擎句柄（`409 DUPLICATE_DOWNLOAD_TASK`）；下载保存目录锚定 `DataPoolSandbox`，对直链及磁力附属参数全面执行含 IPv4-in-IPv6 解包与简写 IP 拦截的公网 SSRF 检查；创建任务前将保存目录既有文件 `os.lstat` 快照、确认落盘文件指纹及离线待删大清单分别拆盘至 `snapshots/<task_id>.json`、`verified/<task_id>.json` 与 `cleanup_manifests/<task_id>.json`（上限 `8 MiB` 且按二分法有界截断、兼容迁移旧内联 `preDeleteManifest`，所有任务附属文件均延迟至主状态 `_persist_locked()` 成功后才执行 `unlink`，且 `host_save_dir` 在已挂载数据池上消失时立即完结清理、仅对未挂载离线池及未明文件清单的同/父子目录活跃兄弟任务推迟删除），使重复调用 `verify_complete` 严格幂等且 `deleteWithFiles=true` 仅清理归属匹配的落盘文件与独占断点。
  5. **社区插件市场宿主与第一方插件完全解耦及三级单向导航收口（[`frontend/src/App.tsx`](../frontend/src/App.tsx)、[`frontend/src/main.tsx`](../frontend/src/main.tsx)、[`hub/web/app.js`](../hub/web/app.js)、[`adapters/devicemanager/ui/index.html`](../adapters/devicemanager/ui/index.html)、[`frontend/src/workbenches/M5cWorkbenchHost.tsx`](../frontend/src/workbenches/M5cWorkbenchHost.tsx)、[`AGENTS.md`](../AGENTS.md)）**：
     - 从社区插件中心宿主包（`hub-store.js` 与 `hub/web/app.js`）彻底剥离 `DeviceManagerApp`、`M5cWorkbenchHost` 以及任何针对 `devicemanager` / `DeviceManagerUI` / `.dm-shell` 的硬编码回退，将 `openManagedPlugin` 泛化为按 `pluginId` 与插件自身 `<meta name="plugin-shell-selector">` 统一下发加载的通用宿主：声明了内联壳与 `window.XiaomiNasPluginUI[pluginId]` 的第一方插件挂载至隔离 `ShadowRoot`；独立 HTML 插件通过同源外部样式表 `<link rel="stylesheet" href=".../styles.css">`（严格兼容 `style-src 'self'` CSP 全视口铺满）与受控沙箱容器 `<iframe sandbox="allow-scripts allow-same-origin allow-forms allow-downloads">` + 统一「返回插件市场」顶栏承载，确保 8 款第一方插件互不包含、互不影响、互不依赖且允许任意子集（含 0 个）安装运行。
  6. **PR #30 终审（1 P1 + 7 P2，基线 `2d9d952`）全量修复收口**：
     - **`pcbackup`（[`hub/services/pcbackup_service.py`](../hub/services/pcbackup_service.py)、[`hub/security.py`](../hub/security.py)）**：`validate_backup_rel_path` 保留文件名首尾合法空格（对斜杠分段逐段检查空白、`..`、`.del` 后缀及 `.pcbackup-staging`，并校验 `None`/非字符串输入），`plan_incremental_sync` 拦截规范化后冲突的重复 `relPath`（`409 DUPLICATE_REL_PATH`）；`_stream_atomic_replace` 改用固定长度 `.pcbackup.<hex>.tmp`，`atomic_write_private_bytes` 与 `.del`/`.dir.del` 墓碑生成统一将单段文件名限制在 `255` 字节 UTF-8 `NAME_MAX` 以内，确保合法长文件名（`240`–`253` 字符）可完整落盘与归档。
     - **`cloudsync`（[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)）**：二级擦除退出与任务删除在清理位于数据池内的 `.part` 分片前先核实 `DataPoolSandbox.is_pool_ready()`，离线池场景下保留 `cleanupPendingArtifacts` / `deferredPartialCleanup` 以沿用“继续清理”或待池重挂载后安全回收；拆分 `_prepare_task_enqueue_locked`，在 `run_now` / `resume`、`tick_scheduler`、`create_task`、`pause` 与 `delete` 中严格先持久化状态并补齐写盘失败回滚，成功后才入队并唤醒后台线程；将传输中常规进度持久化按 `4 MiB` / `2 s` 合并节流，同时保持 `<= 64 KiB` 分块级暂停与取消响应，并在暂停、出错、确认、完成与 `close()` 停机时立即落盘。
     - **`webdav` & `dockerctl`（[`hub/services/webdav_service.py`](../hub/services/webdav_service.py)、[`hub/services/dockerctl_service.py`](../hub/services/dockerctl_service.py)）**：`webdav` 引入 `secretRef` 两阶段提交（先写入候选凭据并保留旧键、再提交引用新键的 `webdav-state.json`、最后回收失效旧键并在启动时清理未引用孤立候选键），避免半写盘重启出现缺少密码的连接或损坏已有凭据；`dockerctl` 在栈锁内为更新部署快照/还原旧 `compose.yaml`，首次部署通过 `.uncommitted` 标记隐藏于 `list_compose_stacks()` 并在失败时清理半成品文件与空目录；`_parse_iso_timestamp_ms` 完整保留数值时区偏移（如 `+0800 CST`、`+0000 UTC`、`-05:30`、`Z`）后再转换毫秒时间戳与排序。
  7. **PR #30 全仓自审收口修复（2026-11-16，基于 `0c6735c`）**：
     - **核心原语与网关（[`hub/security.py`](../hub/security.py)、[`hub/installer.py`](../hub/installer.py)、[`hub/native_entry.py`](../hub/native_entry.py)、[`hub/server.py`](../hub/server.py)、[`adapters/hub-store/xiaomi-plugin-hub.conf`](../adapters/hub-store/xiaomi-plugin-hub.conf)、[`adapters/devicemanager/runtime/server.py`](../adapters/devicemanager/runtime/server.py)）**：`DataPoolSandbox.create_subdirectory` 改用逐级 `os.lstat` 验证数据池挂载与父目录链防符号链接跳转；`LanAuthManager` 补齐持久化失败回滚（含口令修改、TOTP 启用/停用及防重放步进）；收严 `X-Xiaomi-Authenticated-User` 空头校验并明确支持 `risk_weight=0` 跳过记分、校验非字符串 JSON 请求字段类型与异常 `Content-Length`；`uninstall()` 增加包 ID 与状态清单 ID 一致性校验；`native_entry` 仅对 HTML 响应重写 `__COMMUNITY_BASE_PATH__` 避免误改 JS 资源，对损坏子插件状态 JSON 严格 fail-closed 返回 `404`；`hub/server.py` 完善客户端来源 IP 提取、静态文件目录符号链接防逃逸及请求体截断清理，Nginx 模板补全 `X-Forwarded-Proto $scheme`；`devicemanager` 修复 `read_sensors()` 的 `id` / `avgCelsius` / `tempCount` / `fanCount` 汇总并与 [`frontend/src/DeviceManagerApp.tsx`](../frontend/src/DeviceManagerApp.tsx)（及重建后的 [`adapters/devicemanager/ui/assets/devicemanager.js`](../adapters/devicemanager/ui/assets/devicemanager.js)）对齐。
     - **业务后端与前端契约对齐（[`hub/services/pcbackup_service.py`](../hub/services/pcbackup_service.py)、[`hub/services/pcbackup_companion.py`](../hub/services/pcbackup_companion.py)、[`hub/services/dockerctl_service.py`](../hub/services/dockerctl_service.py)、[`hub/services/webdav_service.py`](../hub/services/webdav_service.py)、[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)、[`hub/services/download_service.py`](../hub/services/download_service.py)、[`adapters/*/runtime/server.py`](../adapters/)、[`frontend/src/lib/m5cWorkbenches.ts`](../frontend/src/lib/m5cWorkbenches.ts)、[`frontend/src/workbenches/DockerWorkbench.tsx`](../frontend/src/workbenches/DockerWorkbench.tsx)）**：全量业务后端统一显式支持 `"15m"`（`900s`）调度周期、严格字符串入参校验（`400 INVALID_FIELD_TYPE`）与空环境变量回退处理；`pcbackup` 将 `/api/jobs/chunk` 降为 `risk_weight=0` 防分片正常上传触发误限流，建任务前置校验目录冲突不留空目录，并恢复中断提交的 `archivedDirDeletes` 目录墓碑，桌面伴侣选择器不可用返回结构化 `503 FOLDER_PICKER_UNAVAILABLE`；`dockerctl` 修复 YAML 块级空值同列兄弟键解析、审计并约束 `driver_opts` 与既有卷 `Options`、精确区分容器 ID 前缀防止同前缀误判为 `miot_central`、规范化 `docker.io/library/` 镜像使用标记及 `image_meta` 清理；`webdav` 修复异常端口号解析、缺失 `rclone` 二进制归类 `127`、失败任务 `nextRunAt` 退避及 `/api/directories` 非法 `target` 校验；`cloudsync` 全链路改用 `_open_regular_file_rb`（`O_NOFOLLOW` + `S_ISREG`）、修正 `--ui-dir` 路径标识为 `115-sync` / `aliyundrive-sync`、强制任务删除等待 IO 静默（超时返回 `409 TASK_IO_BUSY`）并连带清除 `partials/` 与 `manifests/` 内嵌套子目录；`download` 修正异常 URL 端口、UTF-8 字节边界截断与 `.`/`..` 文件名推断，对 `qBittorrent` `amount_left=None` 与并发 `403` 重登串行化加锁，预检状态容量后再建保存目录，在 `deleteWithFiles=True` 路径上按权重记分（`5` 分破坏性权重）并补齐解绑 `OSError` 延迟清理、完成态兄弟文件保护及丢失态 `cancelledPending` 探测回收；前端补齐 `DockerWorkbench` `live` 模式规范化与 `restarting` 状态 / 镜像 / 栈展示。
  8. **PR #30 二次全仓自审深化修复（2026-11-16，基于 `cd4bd23`）**：
     - **HTTP 边界、密钥装载与本地 TOTP 登录表单（[`hub/security.py`](../hub/security.py)、[`hub/server.py`](../hub/server.py)、[`adapters/devicemanager/runtime/server.py`](../adapters/devicemanager/runtime/server.py)、[`hub/native_entry.py`](../hub/native_entry.py)、[`hub/services/webdav_service.py`](../hub/services/webdav_service.py)、[`hub/services/pcbackup_companion.py`](../hub/services/pcbackup_companion.py)、[`frontend/src/App.tsx`](../frontend/src/App.tsx)）**：`LanAuthManager.confirm_totp_enrollment` 允许在同一 30s TOTP 步长窗口内轮换密钥并单调记录 `lastUsedTotpStep` 防回退或同窗重放；`DataPoolSandbox.list_directories` 增强 `os.lstat` / `resolve(strict=True)` 防 TOCTOU 竞争；`hub/security.py`、`hub/server.py`、`devicemanager` 与 `pcbackup_companion` 统一对畸形 IPv6 URL / `Origin` 捕获 `ValueError`（返回 `400 INVALID_URL` / `403 CROSS_ORIGIN_DENIED`）、拦截空 `Host`+`Origin` 组合、`CookieError` 安全兜底、静态路径 `%00` 字节截断防护，以及 `hub/server.py` `/api/auth/login` 同源校验与 `/api/catalog`、`/api/install`、`/api/uninstall` `HubError` 错误码脱敏；`devicemanager` `_load_or_create_secret` 对损坏/软链 `session.key` 严格 fail-closed 并在 `health_only=True` 时跳过装载；`native_entry` 阻止 `GET` 携带请求体与 `Content-Type` 并经 `read_regular_file_bytes` 读取 `ACCESS_FILE`；`webdav_service` 对畸形 IPv6 URL 统一抛出 `400 INVALID_WEBDAV_URL`；[`frontend/src/App.tsx`](../frontend/src/App.tsx)（及重建后的 [`hub/web/assets/hub-store.js`](../hub/web/assets/hub-store.js)）补齐可选 TOTP 动态码输入框 `#lan-totp-code` 及 `MFA_TOTP_REQUIRED` / `INVALID_TOTP_CODE` 自动聚焦。
     - **注册表原子写入、迁移软链防护与云盘传输边界（[`hub/registry.py`](../hub/registry.py)、[`hub/installer.py`](../hub/installer.py)、[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)）**：`hub.registry.atomic_write_json` 拒绝覆写目录/软链并使用 `O_EXCL | O_NOFOLLOW` + `fsync` 原子替换；`hub.installer` 新增 `_copy_regular_tree_no_symlinks` 防护 `dockerctl`/`pcbackup` 旧数据迁移软链逃逸，并将所有 `state/*.json` 读取收口为 `_read_state_file`（`read_regular_file_bytes`）；`cloudsync_service` 修复 `open_part_writer` 及下载分段写句柄以 `O_RDWR`（兼容 `r+b`）并校验 `S_ISREG` 与异常关闭 `fd`，对 OSS `CompleteMultipartUpload` `<ETag>` 执行 XML 转义、以 `_parse_provider_int` / `_safe_int` 取代裸 `int()` 并捕获畸形 OSS Endpoint `urlsplit` `ValueError`，同时为 `RealHttpCloudProviderGateway._qr_115_meta` 补齐 64 项上限淘汰。
  9. **PR #30 独立复审（1 P1 + 7 P2，基线 `4b90aa3`）全量逐项修复收口（2026-11-16）**：
     - **#1 云盘下载保留合法空格与目标路径冲突显式拒止（`b7f93d7`，[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)）**：`normalize_cloud_entry_name` 与 `normalize_cloud_remote_path` 原样保留文件名及目录段首尾合法空格（仅拒绝空白段、`..` 与非法控制符），并在 `Open115TransferAdapter` / `AliyunDriveOpenTransferAdapter` 执行下载写盘前预检相对路径冲突及文件/目录碰撞（抛出 `409 CLOUD_PATH_CONFLICT`），杜绝 `" report.txt"` 与 `"report.txt"` 静默互覆。
     - **#2 Docker Compose 更新候选暂存与未确认部署识别（`9e3411a`，[`hub/services/dockerctl_service.py`](../hub/services/dockerctl_service.py)）**：更新已有编排栈时仅写入 `compose.candidate.yaml` 执行 `compose up`，成功后再通过同目录 `os.replace` 原子切换为正式 `compose.yaml`，使子进程意外中断时保留上次成功提交的定义；`list_compose_stacks()` 为存在候选文件的栈标注 `pendingUpdate: true`，并新增 `list_unconfirmed_compose_deployments()` 与 `get_overview()` 字段 `unconfirmedComposeDeployments` 在重启后识别尚未确认的创建（`.uncommitted`）与更新（`compose.candidate.yaml`）。
     - **#3 云盘重新扫码与普通退出回滚的周期调度队列自愈（`f66ee37`，[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)）**：引入 `_lifecycle_lock` 串行化 `verify_and_save_app_id`、`poll_qr_session`、`logout_active_account` 与 `mutate_task` 生命周期切换；换 App ID 与扫码授权提交前先暂停并保存活跃账号断点、推进 `sessionEpoch`、清空旧队列并等待 IO 静默，保证同账号重扫码不遗留失效 `transferring` 任务；所有退回路径与普通退出持久化失败回滚统一恢复 `_job_queue` 并调用 `_reconcile_restored_jobs_locked` 为中断在途任务重新递增 `runSeq` 入队恢复执行。
     - **#4 云盘令牌轮换写盘失败内存保留与续写恢复（`1b41a42`，[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)）**：`_try_refresh_account_token` 在云端签发新令牌后即便本地 `_persist_locked()` 失败亦在内存保留新 `accessToken`/`refreshToken` 并置 `tokenPersistPending: true`（抛出 `503 TOKEN_PERSIST_FAILED`，不回滚已被单次消费的旧刷新令牌），在 `get_status()` 公开暴露 `tokenPersistPending` 并在 `_persist_locked()`、健康检查与周期任务 `tick_scheduler()` 中自动补落盘清除。
     - **#5 WebDAV `lsjson` 结构化目录列表与端到端空格路径原样传递（`2b1ef1e`，[`hub/services/webdav_service.py`](../hub/services/webdav_service.py)、[`frontend/src/lib/m5cWorkbenches.ts`](../frontend/src/lib/m5cWorkbenches.ts)、[`frontend/src/components/FolderBrowserModal.tsx`](../frontend/src/components/FolderBrowserModal.tsx)）**：远端目录列举由 `lsf` 切换为 `rclone lsjson --dirs-only --no-modtime --no-mimetype`，并在 `normalize_remote_dav_path`、`create_remote_subdirectory`、`setWebdavDirectoryPath`、`computeWebdavRouteSummary` 与 `FolderBrowserModal` 中停止修剪目录段合法首尾空格，确保浏览、保存与执行使用完全一致的路径字符串。
     - **#6 WebDAV 任务路径摘要动态计算与连接更新联动刷新（`5731681`，[`hub/services/webdav_service.py`](../hub/services/webdav_service.py)）**：新增 `_compute_route_summary_locked` 与 `_public_task_view_locked`，在 `get_status()`、`create_task()`、`_prepare_task_run()` 及 `_finish_prepared_task()` 返回视图中按当前 `connectionId` 对应连接名称实时生成 `routeSummaryText`，并在 `upsert_connection()` 中同步刷新受影响任务的 `routeSummaryText`（含写盘失败回滚）。
     - **#7 WebDAV 状态与两阶段凭据读写体积上限对称校验（`ef63bb4`，[`hub/services/webdav_service.py`](../hub/services/webdav_service.py)）**：定义 `MAX_WEBDAV_STATE_JSON_BYTES` 与 `MAX_WEBDAV_SECRETS_JSON_BYTES`（`16 MiB`），在 `_load_state` / `_load_secrets_for_state` 与 `_persist_locked` 中执行对称读写校验，并在写盘前同时预检两阶段中间态 `staged_secrets`、`self._state` 与最终 `referenced_secrets` 的 UTF-8 字节长度（超限返回 `400 FILE_TOO_LARGE` 而不替换磁盘文件）。
     - **#8 局域网登录口令首尾空格原样透传（`4e8e168`，[`hub/server.py`](../hub/server.py)、[`frontend/src/lib/navigation.ts`](../frontend/src/lib/navigation.ts)、[`frontend/src/App.tsx`](../frontend/src/App.tsx)）**：移除 `/api/auth/login` 与前端 `buildLanLoginPayload` / `handleLanLogin` 对 `token` 首尾空格的裁剪（仅保留非空/全空白拒绝判断并继续分别处理 `userId` 与 `totpCode`），同步重建 [`hub/web/assets/hub-store.js`](../hub/web/assets/hub-store.js)，保证含合法首尾空格的自定义口令可正常设定并登录。
  10. **PR #30 二轮独立复审（7 P2 + 前端快照说明，基线 `0717e15`）逐项修复收口（2026-11-16）**：
      - **#1 云盘建任务与生命周期锁互斥对齐（`8499ee0`，[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)）**：`create_task`、`create_tracked_partial_artifact` 与 `start_qr_session` / `check_connection_health` 状态提交段统一纳入 `self._lifecycle_lock, self._lock` 锁序，并校验 `schedulerFrozen` 阻止在退出/切换静默等待窗口内误入新任务，同时 `tick_scheduler` 采用非阻塞 `_lifecycle_lock.acquire(blocking=False)` 避免持锁阻塞与传输工作线程互锁，杜绝 `logout_active_account` 超时回滚误抹除并发已返回成功的任务。
      - **#2 云盘扫码切号新账号工作目录原子回滚（`4fd481b`，[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)）**：将首次授权新账号的 `_account_work_dir(acct_id)` 目录创建迁入 `poll_qr_session` 持久化与状态回滚保护块内；一旦在途旧账号切换期间新账号目录创建或状态写盘失败，连同空白新建目录与 `_state` / `_job_queue` 一并回滚并调用 `_reconcile_restored_jobs_locked()` 恢复旧账号令牌、调度与可续传作业。
      - **#3 WebDAV 目标与执行归属分离（`4a95f13`，[`hub/services/webdav_service.py`](../hub/services/webdav_service.py)）**：为任务拆分 `nextTarget`（当前配置下一次将执行的目标）、`activeRunTarget`（本次运行实际使用的目标）与 `lastExecution`（上次执行结果快照）；仅修改连接显示名时保留完成态并实时更新摘要，而修改远端 URL 或登录用户名时无论已完成还是运行中均将既有结果归属于原目标 `lastExecution`，并把当前任务对新目标状态置为 `queued`（`serverConfirmedCompleted=false`），同时清理停止/启动失败场景的残留 `activeRunTarget`。
      - **#4 Docker Compose 引擎成功后本地提交失败保留待确认状态（`c90a644`，[`hub/services/dockerctl_service.py`](../hub/services/dockerctl_service.py)）**：以 `compose_up_succeeded` 区分引擎执行失败与本地 `os.replace` / `.uncommitted` 提交失败；仅在 `compose up` 前或失败时执行 `_rollback_compose()`，一旦引擎返回 `0` 后本地提交发生 `OSError` 则保留 `compose.candidate.yaml`、`.uncommitted` 与新建挂载目录，并抛出 `500 COMPOSE_COMMIT_FAILED` 供机主核对或重试提交。
      - **#5 共享 NAS 路径与 `mkdir` 入口合法空格保留（`35eb52b`，[`hub/security.py`](../hub/security.py)、[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)、[`hub/services/webdav_service.py`](../hub/services/webdav_service.py)、[`hub/services/pcbackup_service.py`](../hub/services/pcbackup_service.py)、[`hub/services/download_service.py`](../hub/services/download_service.py)）**：移除 `DataPoolSandbox.normalize_logical_and_host_path`、`list_directories`、`create_subdirectory` 与四款插件 `/api/directories/mkdir` 处理器对路径/名称首尾空格的 `.strip()` 裁剪，继续拦截纯空白目录段、首斜杠外前导空白及 `/`、`\`、控制符与 `..` 穿越，保证与远端路径一致的合法空格保留。
      - **#6 云盘下载建任务先验参数与账号状态后再创建 NAS 目录（`bd0b677`，[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)）**：在 `create_task` 前置完成纯逻辑路径、云端路径格式与数据池就绪（`503 DATA_POOL_NOT_READY`）校验并在锁内确认账号已连接且未被锁定后才为下载任务创建缺失的 NAS 目录；若持久化失败则逆序清理本调用新创建的空目录。
      - **#7 局域网登录速率限制仅统计错误凭据与错误 TOTP（`e627536`，[`hub/server.py`](../hub/server.py)）**：`/api/auth/login` 仅在 `INVALID_CREDENTIALS` 与 `INVALID_TOTP_CODE` 时调用 `login_limiter.record_failure()`，不再将正确口令后的二次验证码提示（`MFA_TOTP_REQUIRED`）或后端存储故障（`AUTH_CONFIG_CORRUPTED` / `AUTH_PERSIST_FAILED`）计入失败限流次数。
      - **Docker 工作台未确认部署快照保留与展示（`2826b72`，[`frontend/src/lib/m5cWorkbenches.ts`](../frontend/src/lib/m5cWorkbenches.ts)、[`frontend/src/workbenches/DockerWorkbench.tsx`](../frontend/src/workbenches/DockerWorkbench.tsx)）**：在 `normalizeDockerOverviewPayload` 中保留 `pendingUpdate` 与 `unconfirmedComposeDeployments`，并在 `DockerWorkbench` 摘要卡片、状态横幅与 Compose 标签页渲染未确认新建/更新部署，方便机主核对中断或提交失败的编排。
  11. **PR #30 深度自查隐患集中清扫（2026-11-16，基于 `59af588`）**：
      - **安全原语与网关（[`hub/security.py`](../hub/security.py)、[`adapters/devicemanager/runtime/server.py`](../adapters/devicemanager/runtime/server.py)）**：`SAFE_SUBFOLDER_NAME_RE`、`DataPoolSandbox.normalize_logical_and_host_path` 与 `create_subdirectory` 补齐 `\x7f`（DEL）控制字符拒止；`read_private_json` 对损坏 JSON 与无效 UTF-8 统一抛出结构化 `500 CORRUPTED_STATE_JSON`（不再泄漏裸异常）；`DataPoolSandbox._mkdir_segments_below_pool` 改用单次 `os.lstat` / `FileExistsError` 竞态安全建目录；`devicemanager` `collect_docker` 解析逗号分隔的容器 `Names` 别名列表保护 `miot_central` 并匹配多别名运行统计。
      - **`dockerctl` 与 `webdav`（[`hub/services/dockerctl_service.py`](../hub/services/dockerctl_service.py)、[`hub/services/webdav_service.py`](../hub/services/webdav_service.py)）**：`dockerctl` 支持逗号分隔 `Names` 保护及统计匹配、修复 `deploy_compose_stack` 在 `ensure_private_dir` 失败时遗留已建宿主机绑定目录、移除挂载配置与 `driver_opts["device"]` 对合法首尾空格的裁剪并补齐 `\x7f` 校验、使用 `RLock` 可重入栈锁保护目录枚举与部署、统一 `docker.io/library/` 镜像引用键并限定 `remove_image` 前缀匹配仅作用于十六进制镜像摘要；`webdav` 扩展 SSRF 防护覆盖 `*.localhost`、`ip6-loopback`、`0.0.0.0/8`、`::/96` 与 Teredo 双 IP 解包（同时保持局域网 RFC1918 IPv4 可达），在连接凭据、目录创建及任务名中拒绝 `\x7f` 并屏蔽继承自进程的 `RCLONE_CONFIG_REMOTE_*` 环境变量与标准输入，修复计划任务结果写盘失败时退避推进 `nextRunAt` 避免空转。
      - **`download`、`pcbackup` 与 `cloudsync`（[`hub/services/download_service.py`](../hub/services/download_service.py)、[`hub/services/pcbackup_service.py`](../hub/services/pcbackup_service.py)、[`hub/services/pcbackup_companion.py`](../hub/services/pcbackup_companion.py)、[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)）**：`download` 在 `_assert_public_host` 拦截 `100.64.0.0/10`、`fec0::/10`、`*.localhost`、`ip6-loopback`、`0.0.0.0/8`、`::/96` 与 Teredo 双 IP、支持磁力链大小写与 BEP-9 编号参数（`XT.1`/`TR.1`/`X.PE.1`）解析与 SSRF 检查、移除引擎/清单/清理路径上的首尾空格裁剪、为 `create_task` 补齐失败时新建 `save_path` 空目录回滚与 `_needs_persist_flush` 脏状态恢复落盘、拒绝暂停已核验完成任务（`409 TASK_ALREADY_COMPLETED`）；`pcbackup` 与桌面伴侣保留 `sourcePath` 首尾合法空格并拒绝 `\x7f`、在 `create_job` 持久化失败时回滚新建 `nasTargetPath` 空目录、新增 `dirDeletePlan` 提交前日志记录与重启崩溃恢复提升 `.dir.del` 目录墓碑；`cloudsync` 补齐远端条目名、云端路径与任务名 `\x7f` 校验并拒绝 `pause`/`resume` 已核验完成任务（`409 TASK_ALREADY_COMPLETED`，保留 `run_now` 重跑）。
      - **M5c 工作台纯函数与状态重置（[`frontend/src/lib/m5cWorkbenches.ts`](../frontend/src/lib/m5cWorkbenches.ts)、[`frontend/src/workbenches/CloudSyncWorkbench.tsx`](../frontend/src/workbenches/CloudSyncWorkbench.tsx)、[`frontend/src/workbenches/DownloadWorkbench.tsx`](../frontend/src/workbenches/DownloadWorkbench.tsx)、[`frontend/src/workbenches/WebdavWorkbench.tsx`](../frontend/src/workbenches/WebdavWorkbench.tsx)、[`frontend/src/workbenches/PcBackupWorkbench.tsx`](../frontend/src/workbenches/PcBackupWorkbench.tsx)）**：`isProtectedDockerContainer` 拆分逗号分隔容器别名；`resolveCreateSubfolderAttempt` 保留目录名合法首尾空格同时拒绝 `/`/`\`/`..`/`.`/空父路径及控制符；补全 4 个工作台在切换 `providerId` / `executionMode` 时对过滤器、限速、弹窗、表单及帮助面板等前端状态的完整重置。
  12. **PR #30 三轮独立复审（1 P1 + 5 P2，基线 `aa3a113`）逐项修复收口（2026-11-16）**：
      - **#1 云盘建任务防切号与重授权串号（`543627b`，[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)）**：`get_status()` 与 `/api/auth/reconcile` 公开当前 `sessionEpoch`，`create_task()` 与 `POST /api/tasks` 支持可选 `expectedAccountId` 与 `expectedSessionEpoch` 并在获取 `_lifecycle_lock, _lock` 后先于目录创建核对当前 `activeAccountId` 与 `sessionEpoch`（不一致返回 `409 ACCOUNT_CHANGED` / `409 ACCOUNT_SESSION_CHANGED` 且不落盘不建目录，兼容未传字段的旧调用方）。
      - **#2 Docker Compose 重试保留既有待确认部署（`eee2fb8`，[`hub/services/dockerctl_service.py`](../hub/services/dockerctl_service.py)）**：进入栈锁后先行识别既有 `compose.candidate.yaml` 与 `.uncommitted` 状态；若已有待确认候选则将本次重试写入独立临时文件 `.compose.attempt.<hex>.yaml`，重试失败仅回滚本次新建临时文件与新建目录，保留上次待确认候选与既有已提交 `compose.yaml`，仅在重试成功后再原子提交并清理旧候选与临时文件。
      - **#3 WebDAV 定时器防过期调度重复触发（`6fb6095`，[`hub/services/webdav_service.py`](../hub/services/webdav_service.py)）**：新增 `_is_schedule_due_locked` 并在 `_prepare_task_run(..., scheduled=True)` 两次锁临界区（含置 `status="running"` 前同一临界区）复核任务当前 `schedule` 与 `nextRunAt <= now`；若手动立即执行已推进 `nextRunAt`，过期周期快照自动跳过，同时保持手动 `run_now` 立即执行能力；并在 `_finish_prepared_task` 锁内原子清除 `_running_task_ids`。
      - **#4 PC 备份提交幂等回执（`2ad54ad`，[`hub/services/pcbackup_service.py`](../hub/services/pcbackup_service.py)）**：在任务状态中随 `manifestGeneration` 原子持久化 `lastCommittedSessionId` 与 `lastCommittedGeneration`（并通过 `_public_job_view` 暴露 `manifestGeneration`）；若同一任务重发最近一次成功会话且尚未被新计划取代，直接返回 `200` 幂等回执（`idempotentReplay: true`，同代次且不重复发布文件），被新计划取代（`409 STALE_BACKUP_SESSION`）或未知会话（`404 SESSION_NOT_FOUND`）继续报错。
      - **#5 PC 备份前端工作台路径原样保留（`3009728`，[`frontend/src/lib/m5cWorkbenches.ts`](../frontend/src/lib/m5cWorkbenches.ts)、[`frontend/src/workbenches/PcBackupWorkbench.tsx`](../frontend/src/workbenches/PcBackupWorkbench.tsx)）**：调整 `resolvePcBackupFolderBridgeOutcome` 与新增 `buildPcBackupDraftJob` 仅将 `.trim()` 用于空白校验，选择回包、组件状态、通知预览与任务字段原样保留合法首尾空格（如 `"Archive"` 与 `"Archive "` 逐字符一致）。
      - **#6 原生入口长操作防 503 与非阻塞栈列表（`cfcc5d4`，[`hub/services/dockerctl_service.py`](../hub/services/dockerctl_service.py)、[`hub/native_entry.py`](../hub/native_entry.py)、[`adapters/hub-store/xiaomi-plugin-hub.conf`](../adapters/hub-store/xiaomi-plugin-hub.conf)）**：将 `list_compose_stacks()` / `list_unconfirmed_compose_deployments()` 与本地文件提交/回滚收口至独立元数据锁 `_get_stack_meta_lock`，读取栈列表不再等待慢 Docker 命令；为 `POST /api/images/pull` 与 `POST /api/compose/up` 增加 45s 受界同步等待与 `202 Accepted` + `operationId` 追踪（新增 `GET /api/operations` 区分 `running` / `failed` / `succeeded`）；同步将 `native_entry.py` 长操作 `UnixConnection` 超时提升至 75s、`render_nginx` `fastcgi_read_timeout` 与 `xiaomi-plugin-hub.conf` `proxy_read_timeout` 提升至 90s。
  13. **PR #30 四轮独立复审（GPT-6 Astra + Gemini 4 Hydrogen，基线 `757bd7c`）逐项修复收口（2026-11-16）**：
      - **#1 Docker 总览操作历史去重与单次 YAML 审计（`d74cd58`，[`hub/services/dockerctl_service.py`](../hub/services/dockerctl_service.py)）**：`_finish_operation_success` 通过 `_compact_operation_result()` 剥离历史 `images` 与 `composeStacks` 快照，仅保留轻量结果（`pulledImage` / `stackName` 等）；`list_operations()` 与 `get_overview()["operations"]` 返回不含 `result` 快照的轻量摘要（`operationId`、`kind`、`target`、`operationStatus`、`startedAtMs`、`finishedAtMs` 及失败错误字段），`GET /api/operations?id=<op_id>` 按需返回紧凑详情，同步 `200 OK` 返回仍由 `_run_tracked_operation` 保留完整业务响应；同时将 `start_compose_deploy_operation()` 预审计产出的 `(safe_yaml, pending_host_dirs)` 复用给 `deploy_compose_stack()`，消除 `compose/up` 重复 YAML AST 审计。
      - **#2 云盘建任务/任务操作/退出与解绑全链路账号会话围栏（`0ff35ce`，[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)）**：`POST /api/tasks`、`POST /api/tasks/action` 与 `POST /api/auth/logout`（`/api/auth/unbind`）强制要求非空字符串 `expectedAccountId` 与正整数 `expectedSessionEpoch`（缺失、空字符串或类型非法在创建目录或改状态前直接返回 `400`），并在后端 `create_task`、`mutate_task` 与 `logout_active_account` 的 `(_lifecycle_lock, _lock)` 临界区内先于目录创建、任务变更或账号退出/擦除执行校验（账号切换返回 `409 ACCOUNT_CHANGED`，同账号重授权返回 `409 ACCOUNT_SESSION_CHANGED`，已退出返回 `409 ACCOUNT_NOT_CONNECTED`）。
      - **#3 网关代理令牌与 `X-Xiaomi-Authenticated-User` 强绑定、Nginx 头剥离及直连 mTLS 解耦共存（`ae79dc2`，[`hub/native_entry.py`](../hub/native_entry.py)、[`hub/security.py`](../hub/security.py)、[`hub/server.py`](../hub/server.py)、[`adapters/devicemanager/runtime/server.py`](../adapters/devicemanager/runtime/server.py)、[`adapters/devicemanager/xiaomi-device-manager.conf`](../adapters/devicemanager/xiaomi-device-manager.conf)、[`adapters/hub-store/xiaomi-plugin-hub.conf`](../adapters/hub-store/xiaomi-plugin-hub.conf)、[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)、[`hub/services/dockerctl_service.py`](../hub/services/dockerctl_service.py)、[`hub/services/pcbackup_service.py`](../hub/services/pcbackup_service.py)、[`hub/services/webdav_service.py`](../hub/services/webdav_service.py)、[`hub/services/download_service.py`](../hub/services/download_service.py)）**：在两份直连 Nginx 反代模板显式清空 `X-Xiaomi-Authenticated-User`、`X-Xiaomi-Client-Role` 与 `X-Xiaomi-Proxy-Token`；由 `native_entry.install()` 原子生成 `0600` 共享密钥 `/data/plugin/plugin-hub/gateway-proxy-token`，`cgi_main()` fail-closed 加载并随 `page_request()` 注入 `X-Xiaomi-Proxy-Token`；各服务端 CLI 同步加载共享 `proxy_token`；严格禁止在 `proxy_token=None` 或未验证 `X-Xiaomi-Proxy-Token` 时采信 `X-Xiaomi-Authenticated-User`（一律判定身份冲突返回 `403`），并将 CGI 网关通道（`X-Xiaomi-Proxy-Token` + 白名单账号头）与直连 Nginx mTLS 通道（`X-Xiaomi-Client-Verify == SUCCESS` + 管理员证书 DN，无账号头）解耦，同时支持 `NATIVE_ACCESS_FILE` 启用时两条通道独立共存。
  14. **PR #30 六轮复审前深度自查隐患清扫（2026-11-16，基于 `cc27d7a`）**：
      - **后端原子回滚与清理状态锁护栏（[`hub/services/webdav_service.py`](../hub/services/webdav_service.py)、[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)）**：`WebdavBackend.create_task` 为 `download` 方向追踪本次新建的 NAS 子目录，在 `ensure_host_dir` 或 `_persist_locked()` 失败时逆序回滚空目录而不误删既有父目录；`CloudSyncBackend.mutate_task` 对处于 `cleanupPendingArtifacts` / `schedulerFrozen` 锁定态的账号一律返回 `409 CLEANUP_INCOMPLETE_LOCKED` 阻止修改队列与任务状态，并在 Level-1 回退退出（`wipeLocalData=false`）、切换 App ID 与同/跨号扫码重授权提交后清除残留 `cleanupPendingArtifacts` 避免重登卡死。
      - **非 mTLS HTTPS 入口兼容、路由重定向、静态 MIME 与安装恢复健壮性（[`hub/server.py`](../hub/server.py)、[`hub/security.py`](../hub/security.py)、[`adapters/devicemanager/runtime/server.py`](../adapters/devicemanager/runtime/server.py)、[`hub/installer.py`](../hub/installer.py)、[`hub/cli.py`](../hub/cli.py)）**：区分 Nginx 无证书 HTTPS 默认下发的 `X-Xiaomi-Client-Verify: NONE`（无 `X-Xiaomi-Client-DN` 时不判定为 mTLS 失败，恢复局域网 HTTPS 登录与网关共存，同时继续以 `403` 拦截 `FAILED`、`NONE + DN`、伪造角色头及无 `X-Xiaomi-Proxy-Token` 账号头）；`devicemanager` 补齐无尾斜杠 `/plugin/<uid>/devicemanager` 带 query `302` 重定向及 `.js`/`.mjs`/`.css`/`.svg` 显式 MIME 映射；`HubInstaller._deploy_hub_restore_runtime` 显式赋权 `native-api.cgi`/`native-page.cgi`（`0o755`）与目录可遍历权限并在版本轮换时保留 `current/hub/web/config`；`install()` 将 `staging`/`backups` 根目录收口至 `0o700` 并在提交或完整回滚后清理 `backups/<op_id>`；`restore_managed()` 增加逐插件异常隔离及 `managed`/`userId`/`id` 校验，联合 [`hub/cli.py`](../hub/cli.py) 异常捕获与 `ok=false` 非零退出码避免单份坏状态阻断整机开机恢复。
      - **ShadowRoot 隔离与严格 CSP 样式收敛（[`frontend/src/DeviceManagerApp.tsx`](../frontend/src/DeviceManagerApp.tsx)、[`frontend/src/index.css`](../frontend/src/index.css)、[`adapters/devicemanager/ui/app.js`](../adapters/devicemanager/ui/app.js)）**：`resolveDeviceManagerBasePath` 与 `resolveMetaToken` 在嵌入宿主 `ShadowRoot` 时严格仅检索 `shadowHost` 内部节点，杜绝空令牌或空路径回退误读插件中心宿主 `<meta>` 与 `/plugin/<uid>/pluginhub` 路径；移除 `adapters/devicemanager/ui/app.js` 回退渲染内联 `style="margin-bottom:6px"`，改由外链 `.dm-chart-summary` 样式类承载以完全兼容 `style-src 'self'` CSP，并同步重建 [`adapters/devicemanager/ui/assets/devicemanager.js`](../adapters/devicemanager/ui/assets/devicemanager.js)、[`adapters/devicemanager/ui/styles.css`](../adapters/devicemanager/ui/styles.css) 与 [`hub/web/styles.css`](../hub/web/styles.css)。
  15. **PR #30 第五轮复审（Gemini 4 Hydrogen，基线 `cc27d7a`）逐项修复收口（2026-11-16）**：
      - **#1 [P1] 分离通道级 `proxy_token` 与网关 `cgi_proxy_token` 并收口 7 处 TCP 回退为非可信代理（`f52634b`，[`hub/security.py`](../hub/security.py)、[`hub/server.py`](../hub/server.py)、[`adapters/devicemanager/runtime/server.py`](../adapters/devicemanager/runtime/server.py)、[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)、[`hub/services/dockerctl_service.py`](../hub/services/dockerctl_service.py)、[`hub/services/pcbackup_service.py`](../hub/services/pcbackup_service.py)、[`hub/services/webdav_service.py`](../hub/services/webdav_service.py)、[`hub/services/download_service.py`](../hub/services/download_service.py)）**：为 `ZeroTrustPluginHTTPServer`、`HubWebServer`、`DeviceManagerHTTPServer` 及其全部子类新增独立 `cgi_proxy_token` 参数（不触发 TCP `trusted_proxy=True`）；恢复 `_is_trusted_proxy()` 在配置非空 `proxy_token` 时无条件强制校验 `X-Xiaomi-Proxy-Token`（省略该头携带伪造 mTLS 头一律 `403`）；Unix Socket 入口传 `proxy_token=None, cgi_proxy_token=proxy_token` 维持 Nginx mTLS 与 CGI 双通道共存，7 处 CLI TCP 回退分支统一收口为 `trusted_proxy=bool(args.dev), proxy_token=None, cgi_proxy_token=None`，确保即便磁盘存在 `native-access.json` 与 `gateway-proxy-token` 时 LAN 直连 TCP 仍忽略 `X-Real-IP`、触发 `429` 限流并签发 `lan_direct` 会话。
      - **#2 [P2] 云盘 `cleanup_incomplete` 响应回传新 `sessionEpoch` 与 `activeAccountId`（`352d9c1`，[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)）**：在 `logout_active_account()` 的 I/O 未静默与文件删除失败两处 `cleanup_incomplete` 返回体中补充当前递增后的 `sessionEpoch` 与 `activeAccountId`，消除同弹窗原地重试“继续清理”（`actionType: "continue_cleanup"`）因持有旧代次而触发 `409 ACCOUNT_SESSION_CHANGED` 自锁。
- **运行的验证与结果**：
  - 本地 Windows 11 / PowerShell 7 / Python 3.14 / Node.js：
    - 前端全链路构建与测试：`npm run typecheck`、`npm run test:unit`（64/64 通过，含 ShadowRoot 元数据隔离断言）与 `npm run build` 均通过，`tests.test_frontend_build_gate` 验证产物哈希完全同步。
    - Python 全量与定向回归：自查及第五轮复审修复累计本地通过 `tests.test_security_baseline`、`tests.test_devicemanager_monitoring`、`tests.test_native_entry`、`tests.test_m4_experience_and_delivery`（56/56 通过，含通道 `proxy_token` 省略拒止、7 处 CLI TCP 回退 `trusted_proxy=False` / `429` / `lan_direct` 验证）及 `tests.test_cloudsync_backend`（41/41 通过，含 HTTP `cleanup_incomplete -> continue_cleanup` 端到端闭环验证）。
  - GitHub Actions Ubuntu CI 全量门禁（Markdown 相对链接检查、Node 22 前端构建新鲜度校验、`root`/`www-data` 真实进程身份降权 Unix Socket 隔离验证、全套 Python 单元与 8 插件离线目录构建/安装/恢复集成验证）：将在本轮收口提交推送后监控全量绿灯结果。
- **尚未验证的真机与外部依赖条件**：
  - 7 款新第一方后端尚未授权部署至 RP05 真机 systemd / Nginx 环境；`115sync` 与 `aliyundrivesync` 的真实开放平台账号扫码与外网令牌刷新仍待用户授权真实账号后验证（离线与未授权环境下绝不伪造授权成功）。
- **下一项具体工作**：将 M5c 前端工作台 `live` 模式请求与新第一方后端接口联调合流，切换 7 款插件 `vite.config.mts` 与 `adapters/<id>/spec.json`（含 `firstPartySocketBridge: true` 及 systemd 启动单元切换）为独立本地静态与运行时闭包，并进入 **M5d · 全端视觉走查、无障碍审计与性能压测**。

