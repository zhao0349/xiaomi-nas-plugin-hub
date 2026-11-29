# 部署与回退计划

本文件描述当前打包、部署、恢复与回退的技术步骤，**不构成真机执行授权**；涉及真实设备变更、版本发布或破坏性清理时，须遵守 `AGENTS.md` 中的任务授权边界。

截至 PR #32（2026-11-23 合并），项目已完成 8 款第一方插件固定版本签名包构建与校验工具链，并在 RP05 上完成了局部实机验证（8 款插件洁净签名包部署、统一 Hub 原生入口、独立 LAN HTTPS 面板 `:18443`、Docker Compose 部署与清理、下载引擎部分控制及重启自动恢复）。面向普通用户的一键部署、更新、修复、可控卸载与诊断包导出流程规划在 [项目路线图](ROADMAP.md) P2 阶段落地。

## 固定版本可验证包生成与升级说明

1. **生成固定版本签名目录与校验清单**（具体参数以当前脚本 `--help` 为准；私钥须事先存在或按脚本支持的方式显式创建）：
   ```powershell
   $signingKey = "C:\path\to\signing-key.pem"

   # 构建机使用 Pillow 校验 PNG
   python -m pip install Pillow

   # 从仓内适配器生成八款插件签名包，自动获取并校验 WebDAV 的官方 rclone
   python -X utf8 scripts/build_catalog.py `
     --signing-key $signingKey `
     --output artifacts/catalog

   # 运行完整性、分离签名、SHA256SUMS.txt 与隐私扫描验证，生成 verification.json
   python -X utf8 scripts/verify_release.py --catalog-dir artifacts/catalog
   ```
   离线构建正式包时，通过 `--rclone-bin <path>` 指定已取得的固定版本 Linux ARM64 可执行文件。构建脚本校验其 SHA-256 后写入 WebDAV 包。离线测试或 CI 可使用 `--allow-missing-rclone` 跳过该文件，此时生成的 WebDAV 包仅供测试。
2. **各插件升级与回退数据保留契约**（具体版本号以各 `adapters/<plugin>/spec.json` 与生成的 `catalog.json` 为准）：
   - `devicemanager`（统一监控与设备管家）：卸载时清理 `/data/plugin/xiaomi-device-manager/releases/` 下的受管程序版本及 `current` 软链，同时移除本项目专属的服务和入口资源；完整保留持久化状态目录 `/data/plugin/xiaomi-device-manager/state/`（`history.json`、`config.json`、`ups-timer.json`、`session.key`）。UPS 断电自动关机策略默认关闭，须由用户在插件内显式开启。
   - `dockerctl`：持久化运行状态位于 `/data/backup/plugins/dockerctl/state`，Compose 定义位于 `/data/backup/plugins/dockerctl/compose/*`，受管二进制位于 `/data/plugin/dockerctl/bin`。新服务启动后若回退，先确认新服务已停止再恢复旧版本程序，默认保留上述目录且绝不自动清除 Docker 容器、镜像、卷与网络。
   - `pcbackup`：持久化状态目录位于 `/data/backup/plugins/pcbackup/state`；默认安装、升级、回退与卸载均完整保留该目录中的备份任务与断点记录。
   - `motrix` 与 `qbittorrent`：通过第一方 per-plugin Unix Socket 网关与独立 `0600` `gateway-proxy-token` / `native-access.json` 接入，持久化状态位于 `/data/backup/plugins/<id>/state`，受管下载引擎配置位于 `/data/plugin/<id>/engine-config`。默认卸载不删除任务状态或 `/nas/pool0` 用户下载文件；显式清理第一档配置时会连带清理上述 `state` 与 `engine-config`。若宿主机上仍存在受管下载引擎容器（`xiaomi-hub-motrix` / `xiaomi-hub-qbittorrent`）或仍挂载 `/data/plugin/<id>/engine-config` 的容器，安装器将在清理前置校验与停服后复检阶段返回 `409 ENGINE_CONTAINER_EXISTS` 拒绝执行配置清理；当存在上述引擎产物但 Docker 不可用或检查失败时同样 fail-closed 返回 `409 ENGINE_CONTAINER_CHECK_FAILED`，提示机主先在对应下载插件内卸载受管引擎容器。
   - `webdav` / `qbittorrent` / `115sync` / `aliyundrivesync`：程序版本文件仅清理 `current` 与 `releases/`，卸载同时移除本项目专属的服务和入口资源；完整保留各插件 `releaseRoot` 下的持久化配置/数据目录及用户数据池文件，并通过受管开机恢复机制在重启后自动还原已安装插件的易失 UI 目录。

## 部署前检查

1. 确认目标设备与操作范围已获得机主明确授权；确认型号、固件版本、架构、客户端版本、root/SSH、Docker/Python 与磁盘空间。
2. 清点应用注册、端口、Nginx、systemd、容器及已有恢复服务，只读盘点优先。
3. 在私有位置保存相关配置、程序版本与服务启用状态，记录用户数据所在位置；严禁将设备备份或凭据提交至仓库。
4. 使用固定版本签名包，首次安装须独立确立本项目发行公钥的可信来源并固定信任锚，校验签名和校验和，列明本次会变更的资源。

## 一键部署、信任锚固定与诊断导出（P2-A / P2-B，已完成离线与 CI 验证，待 RP05 实机验收）

面向真机日常部署与运维，仓库提供极薄 POSIX `sh` 引导入口 [`scripts/deploy.sh`](../scripts/deploy.sh)（内部转发至 [`hub/deploy.py`](../hub/deploy.py)）；普通用户优先使用 Shell 入口，开发调试与 CI 可直接调用 `python3 -m hub.deploy`：

1. **只读环境预检（不写入任何文件）**：
   ```sh
   sh scripts/deploy.sh preflight --user-id u10001
   ```
   支持 `--json`（稳定结构化输出）与 `--root <dir>`（传入非 `/` 目录时自动禁用宿主机 `systemctl`/`nginx` 执行，仅作隔离验证）。

2. **首次部署与独立发行信任锚（Fail-Closed）**：
   - **禁止自举盲信与无来源 TOFU**：首次 `install` 必须显式指定带外可信来源 `--public-key-sha256 <64位DER公钥指纹>` 或 `--trusted-public-key <可信PEM路径>`，校验通过后将其独立持久化至 `/data/plugin/plugin-hub/trusted-repository-public.pem`（父目录与文件受属主和权限保护）。
   - **开发期与正式 Release 前信任边界说明**：截至当前正式 Release 前开发阶段，仓库尚未单独确立第三方/官方隔离的预置引导分发通道；若将来由同源 GitHub 仓库分发预置指纹的一键引导脚本与发行包，则引导脚本与发行包共享同一仓库/账号控制权，须在发布说明中如实标注该威胁模型，独立正式引导通道计划在 P3 首次公开发布前随官方信任根一并交付。当前离线、自建与 Fork 场景统一使用：
     ```sh
     OWNER_ID='u10001'
     CATALOG='/path/to/catalog'
     KEY_SHA256='替换为从可信渠道取得的 64 位公钥指纹'
     sh scripts/deploy.sh install --user-id "$OWNER_ID" --catalog "$CATALOG" --public-key-sha256 "$KEY_SHA256" --dry-run
     sh scripts/deploy.sh install --user-id "$OWNER_ID" --catalog "$CATALOG" --public-key-sha256 "$KEY_SHA256"
     ```
   - 将上面的三项示例值换成实际机主账号 ID、签名目录和公钥指纹。在 root SSH 交互终端执行正式安装时，按提示输入两次局域网管理口令（至少 12 个字符，输入时隐藏）。预演（`--dry-run`）跳过设密。安装完成后，同一局域网的浏览器打开 `https://<NAS-IP>:18443`，输入机主账号 ID 和刚设置的口令。登录后可在右上角菜单选择「修改局域网管理口令」。
   - 旧设备如果一直使用安装时生成的初始凭据，可以用新版部署文件和匹配的签名目录，在 root SSH 交互终端重新运行上述 `install` 命令，设置首个口令。已经设置过口令的设备在重复安装、升级和修复时保留原口令。
   - 自动化首装可在 `install` 命令末尾添加 `--lan-password-stdin`，通过标准输入提供一行口令。已有非交互脚本若省略该选项，会沿用初始凭据的登录方式。
   - 后续升级、修复、开机恢复及服务后端均默认复用已固定的 `/data/plugin/plugin-hub/trusted-repository-public.pem`，拒绝静默替换或在信任锚异常丢失后自动降级；并发执行通过 `/run/lock/xiaomi-plugin-hub-deploy.lock` 互斥（退出码 `2`）。

3. **升级、修复与显式密钥轮换**：
   - `upgrade`（保留受管插件、配置、状态、原生投影与信任锚）：`sh scripts/deploy.sh upgrade --user-id u10001 --catalog /path/to/new-catalog`
   - **P2 之前尚未固定信任锚的存量设备**：因尚未生成 `/data/plugin/plugin-hub/trusted-repository-public.pem`，直接执行 `upgrade`（即使附带 `--public-key-sha256`）仍会按 fail-closed 原则报错 `TRUST_ANCHOR_MISSING`（拒绝在升级路径静默补建信任锚）；请改用 `sh scripts/deploy.sh install --user-id u10001 --catalog /path/to/catalog --public-key-sha256 <SHA256>` 带外固定信任锚并刷新 Hub 运行时（从 PR #32 等开发期旧版迁移时，请先按下方「开发期洁净重装边界」备份并清理安全状态）。
   - 仅当显式传入 `--rotate-trust-anchor` 并同时提供新的带外可信来源与对应签名目录时，才允许原子切换信任锚，且校验失败或中途异常时自动回滚至旧版信任锚与目录。
   - 若回滚未完成，命令返回 `ROLLBACK_INCOMPLETE`，并在 `details.backupPath` 给出备份位置。再次安装、升级或修复前应先保存该备份并核对恢复失败项；上述操作成功后会清理旧部署备份。
   - `repair` 使用设备上已安装版本的模板重建入口和服务，并保留已固定的信任锚。若运行时源文件已缺失，使用完整版本的部署脚本及已签名目录执行 `upgrade`。修复命令为 `sh scripts/deploy.sh repair --user-id u10001`。
   - `uninstall`（默认保留已安装插件、插件配置、信任锚、Hub 安全配置与 `/nas/pool0` 用户数据；支持按需显式附加 `--uninstall-plugins`、`--clean-security`、`--remove-trust-anchor`）：`sh scripts/deploy.sh uninstall --user-id u10001 --dry-run`

4. **一键白名单诊断信息导出（P2-B）**：
   - **CLI 只读导出（`hub.cli diagnostics`）**：默认仅导出严格字段白名单下的宿主机摘要、预检状态、信任锚 SHA-256 指纹与受管插件/投影状态，不读取密码、Token、Cookie、私钥、完整环境变量、原始配置文件或 `/nas/pool0` 用户文件；日志默认关闭，仅在显式加 `--include-logs` 时采集受管 unit 最近 60 分钟警告/错误日志并经双阶段丢弃与脱敏，全局 JSON 硬上限 `512 KiB`：
     ```sh
     python3 -m hub.cli --user-id u10001 diagnostics --output /tmp/xmhub-diag.json
     ```
   - **Hub Web 面板导出**：顶栏「诊断导出」按钮打开统一弹窗，调用只读 `GET /api/diagnostics?includeLogs=0|1`（需管理员鉴权且拒绝对任意 systemd unit 或路径参数探针），先以纯文本预览完整快照，点击「下载诊断文件 (.json)」确保下载字节与预览完全一致，不自动上传或落盘至 NAS。

## 分步部署与验证流程

1. 部署统一插件中心入口（`hub-store`）与开机恢复组件（`hub-restore`），保留小米官方市场与原厂应用。
2. 验证官方应用及插件中心自身健康状态（含原生客户端入口与独立 LAN HTTPS `:18443` 面板）。
3. 优先部署 `devicemanager` 等单一业务插件样本，验证注册、页面访问、升级与卸载。
4. 在授权范围内验证实际重启恢复，再按需部署其余第一方业务插件。
5. 业务任务空闲时执行升级；各插件先独立验证，再检查实际需要的并发组合。

## 失败与回退

停止失败插件的变更，恢复本批自有的程序、服务与代理配置，校验 Nginx 配置后再重载。注册表仅回退目标插件条目，避免用旧整表覆盖其他应用的新变化。停用旧恢复服务需与本次迁移记录对应。

默认保留用户下载、备份、同步文件及插件配置；回退时亦自动恢复因清理安装而暂存的原有配置。严禁以卸载或重装为理由清空 `/nas/pool0` 等用户业务数据目录或现有 Docker 容器与卷。

## 卸载与目录归属原则

- **三类目录分离与开发期零兼容策略**：程序安装目录、插件配置目录与用户业务数据目录保持分离；当前仍处于正式 Release 前开发阶段，仓库不维护历史兼容层与旧版迁移接管逻辑，默认假设全新洁净环境安装（待发布正式 Release 后再恢复与固化跨版本配置兼容）。
- **两档受控清理能力**：`hub/installer.py`、`hub/cli.py`（`--clean-config` / `--clean-all`）与 `hub/server.py`（`/api/install` 与 `/api/uninstall` 支持 `cleanMode` + 强制 `confirmClean=true`）默认采用 `"none"` 保留全部配置与状态；前端卸载确认弹窗默认保留全部配置，并允许按需勾选：
  - **第一档（`config` / `--clean-config`）**：清理插件自身状态目录（`devicemanager` 为 `/data/plugin/xiaomi-device-manager/state`，其余插件为 `/data/backup/plugins/<id>/state`；`motrix` 与 `qbittorrent` 额外包含 `/data/plugin/<id>/engine-config`，且执行前及停服后均会检测受管下载引擎容器及 `engine-config` 挂载依赖，容器仍存在时返回 `409 ENGINE_CONTAINER_EXISTS`，检查失败时同样 fail-closed 返回 `409 ENGINE_CONTAINER_CHECK_FAILED` 拒绝清理）。
  - **第二档（`all` / `--clean-all`，仅 `dockerctl` 额外可见并生效）**：在第一档基础上额外清理 `/data/backup/plugins/dockerctl/compose` 与 `/data/plugin/dockerctl/bin`。
  - **永久隔离红线**：两档清理执行前均逐级校验非符号链接与白名单前缀，**永不删除 `/nas/pool0` 用户数据池、Docker 容器/镜像/存储卷/网络及小米原厂应用资源**。
- **开发期洁净重装边界（含 Hub 自身安全配置）**：从 PR #32 等开发期旧版洁净重装时，单独卸载业务插件或执行默认 `--withdraw` 并不会清除 `/data/plugin/plugin-hub/security/lan-auth.json` 与 `/data/plugin/plugin-hub/session-signing.key`；若残留包含已废弃 TOTP 字段的旧版 `lan-auth.json`，新版 `LanAuthManager` 将判定配置损坏（`AUTH_CONFIG_CORRUPTED`）并由 `_verify_session()` 同步阻断 LAN `:18443` 与原生 App 入口（401）。经机主明确授权并在宿主机私有位置完成备份后，应先停用 `xiaomi-plugin-hub.service`，再通过 `python3 -m hub.native_entry --withdraw --clean-security`（默认不带该参数仍保留安全配置；清理前会先校验全部安全路径非符号链接，校验失败不会提前撤下入口）一并清理 `/data/plugin/plugin-hub/session-signing.key`（使所有已签发 30 天旧会话全部失效）与 `/data/plugin/plugin-hub/security/` 下的 `lan-auth.json`、`revoked-sessions.json`、`trusted-login-sources.json`、`risk-freeze.json`，同时保留 `/data/plugin/plugin-hub/admin-token` 与 `/data/plugin/plugin-hub/tls/` 证书目录，随后按洁净环境流程重新安装（仓库不恢复旧版配置自动迁移兼容逻辑）。

## 更新维护

维护独立发行签名身份：使用本项目发行私钥签名、固定可信发行公钥验签。私钥留在发布环境之外的私有位置，严禁进入仓库或 NAS 安装包。当前仅维护仓内第一方适配插件，不接入上游自动覆盖更新。
