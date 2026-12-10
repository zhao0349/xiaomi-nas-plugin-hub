# Docker 控制台（`dockerctl`）专项安全规范

本文件定义第一方插件 **Docker 控制台（`dockerctl`）** 专属的权限模式、原厂系统保护边界、Compose 编排审计与第三方引擎信任规则。全仓通用认证与确认要求见 [`../../docs/SECURITY_ARCHITECTURE.md`](../../docs/SECURITY_ARCHITECTURE.md)，小米 NAS 宿主环境限制见 [`../../docs/RUNTIME_CONSTRAINTS.md`](../../docs/RUNTIME_CONSTRAINTS.md)。

## 1. 双模式权限与带外授权契约

`dockerctl` 直接管理宿主机 Docker Daemon，默认使用普通编排模式。要开启宿主级权限模式，机主须先在 Docker 工作台或 root SSH 终端发起申请，再于 10 分钟内在 root SSH 终端使用本次申请的批准码完成授权；实机覆盖与待补边界见[验收基线](../../docs/VALIDATION.md#rp05-实机覆盖与边界)。

| 对比项 | 普通编排模式（默认） | 宿主级权限模式 |
| :--- | :--- | :--- |
| 默认状态 | 启用 | 关闭（`DISABLED`） |
| 开启条件 | 普通管理员登录会话即可使用 | 在 Docker 工作台或 `root SSH` 发起申请，再于 10 分钟内在 `root SSH` 终端使用本次批准码完成授权 |
| Compose 安全约束 | 严格拦截危险内核能力与任意宿主路径暴露 | 放宽普通隔离限制以支持特权能力（按风险分组展示并要求知情确认） |
| 本项目操作原厂红线 | **严禁触碰** `miot_central`、`/data/docker`、`/nas/pool0/*/bak` | **严禁触碰** `miot_central`、`/data/docker`、`/nas/pool0/*/bak` |
| 容器自身宿主行为 | 受限于常规编排隔离基线 | 取决于实际授予给容器的能力，不由项目代为担保 |

### 三层授权职责与 `DISABLED → PENDING → ENABLED` 状态机
当机主确需运行 `network_mode: host`、设备直通、`SYS_ADMIN` 等特权能力、挂载数据池外的普通系统目录，或安装自定义非官方摘要 `docker-compose` 时，必须经过三层彼此不可替代的核验：

1. **网页常规管理认证**：确认当前是合法登录后的机主管理会话。
2. **`root SSH` 宿主级授权（`DISABLED → PENDING → ENABLED`）**：
   - 状态持久化于 `/data/backup/plugins/dockerctl/state/host-privilege.json`（私有 `0600`，符号链接、权限越界或损坏 JSON 一律 fail-closed 视为 `DISABLED`），服务端与 CLI 每次实时从磁盘重读，无需重启服务。
   - **网页申请**：以下接口均位于 `/api/host-privilege/` 下，由已认证的管理会话发送 `POST` 请求。仅当状态为 `DISABLED` 时，打开申请弹窗才可通过 `request/init` 获取凭证；首次勾选确认框时网页向 `request/confirm` 提交凭证与 `confirmed: true`，服务端收到确认并用单调时钟核实自签发起已满 3 秒后，才接受 `request` 转为 `PENDING` 并签发有效期 10 分钟的单次批准码。
   - **SSH 申请与批准**：CLI 入口为 `python3 /data/plugin/dockerctl/current/server.py host-privilege`。机主也可直接在 `root SSH` 中执行 `request` 子命令进入 `PENDING`，从输出中的 `sshApproveCommand` 取得完整批准命令；无论从哪个入口发起，均须在 10 分钟内以 `root` 执行 `approve --code <CODE>` 才可进入 `ENABLED`（批准时可通过 `--ttl-hours <N>` 指定有效期，省略则持续至显式撤销或清理授权状态；状态文件仅认可 `enabledVia: "ssh_approve"`，旧的 `ssh_enable` 记录按 `DISABLED` 处理）。日常可通过 `status` 查看当前状态，或以 `root` 执行 `revoke` 立即撤销。
   - **网页取消与撤销**：尚在等待批准时，可通过 `pending/cancel` 直接取消申请（已是 `DISABLED` 时重复调用也会幂等成功）；若已处于 `ENABLED`，该接口会返回 `409 HOST_PRIVILEGE_ENABLED_REQUIRES_REVOKE`，此时需打开撤销弹窗通过 `revoke/init` 取得凭证，并在签发起满 1 秒后调用 `revoke` 回到 `DISABLED`。
   - **弹窗凭证**：后续提交须原样带回当前操作对应的 `challengeId`、`nonce` 与整数 `issuedAtMs`。服务端在内存中只保留一份当前凭证（有效期 `300` 秒），重新签发、服务重启、提交成功或凭证不匹配均会使现有凭证立即作废；仅确认或等待时间尚未满足时可沿用同一凭证重试。关闭弹窗时，网页会调用 `request/cancel` 或 `revoke/cancel` 主动销毁凭证，但已落盘的授权状态保持不变。
3. **高影响操作知情确认**：在 `ENABLED` 下提交越过普通边界的 Compose 或非官方 Compose 下载时，服务端先返回 `409 HOST_PRIVILEGE_CONFIRM_REQUIRED` 及按能力分类的真实影响列表（首次 `409` 不得创建任何目录或任务）；仅当请求显式传回 `confirmHostPrivilege: true`，**且在加锁部署前的瞬间实时复核状态仍是 `ENABLED`**，才允许真正执行。

- **带外不可绕过**：网页确认框只防误操作，不能替代 `root SSH` 提权；任何正常管理接口不能自行推进 `PENDING → ENABLED`。
- **单套结构化审计器**：普通与宿主级模式共用同一个 AST 审计函数 `audit_and_rewrite_compose_yaml`，绝不拆两套审计也不建零散权限开关；宿主级放宽只允许特定的高权限编排配置通过，依然严守严格 YAML/JSON 解析、未转义 `${...}` 插值拦截、拒绝 `build:` 与 `env_file:`、数组传参（防 Shell 注入）、剥离敏感环境变量与部署提交锁。
- **撤销生效时机与存量容器**：撤销宿主级授权后，队列中尚未执行的高权限任务立即中止回滚候选配置，已安装的第三方摘要 Compose 也立刻拒跑并返回 `403 COMPOSE_ENGINE_UNTRUSTED`（保留磁盘文件供重新开启后使用）。已经跑起来的现有存量容器不会因撤销而自动销毁。

## 2. 保护边界与真实隔离说明

### 2.1 `dockerctl` 服务端自守红线（两模式均绝对禁止）
1. **保护系统核心容器 `miot_central`**：禁止常规接口或批量操作、`container_name` 冒用、`network_mode: container:miot_central`、`volumes_from` 操控或删除 `miot_central`，也不允许篡改其重启策略；重启该容器必须单独显式提交 `confirmProtectedRestart: true`（否则 `409 PROTECTED_CONTAINER_CONFIRM_REQUIRED`）。
2. **禁止越权读写系统与备份目录**：严禁修改 `/data/docker` 固件分区，也禁止枚举或允许 Compose 直接挂载 `/data/docker` 及 `/nas/pool0/*/bak`（路径检查同时校验标准化 POSIX 路径如 `/nas/pool0/10001/bak`、`..` 与宿主机 `realpath` 解析以截断符号链接跳转，违规统一返 `403 PROTECTED_HOST_PATH_DENIED`）。对于宿主级模式下挂载的数据池外路径，**严禁代用户自动 `mkdir`**，审计器统一改写为长语法并锁定 `bind.create_host_path: false`（传入 `bind.create_host_path: true` 直接拒绝）。
3. **保护数据池属主模型**：数据池 `/nas/pool0/<owner>/data` 内的自动绑定目录顺应既有属主与组权限，且显式设置 `bind.create_host_path: false`；会引发挂载传播或改动宿主机标签的选项须经确认。
4. **CLI 调用隔离**：执行 Docker / Compose CLI 一律使用参数数组（无 Shell 拼接），并剥离服务进程敏感环境变量及 `DOCKER_CLI_PLUGINS_EXTRA_DIRS`。
5. **卷与网络管理边界**：机主可新建和删除普通命名卷及 bridge 网络——建卷仅指定名称，建网支持配置 IPv4 子网、网关及 `internal` 标志，但服务只调用 Docker CLI，绝不修改宿主机防火墙或 NAT。删除前检查所有运行中与已停止容器：只要被占用即拒绝删除；`miot_central` 关联资源、Docker 内置网络（如 bridge/host/none、ingress/`docker_gwbridge`）及 NAS 原厂 `miot_internal` 在任何模式下均禁止删除；普通用户创建的 `internal` 网络按实际占用状态判定。插件卸载或清理档位均不删除用户卷与网络。

### 2.2 普通模式隔离基线
- **AST 审计与禁应用特例**：拦截未转义变量、非字面量安全参数和危险能力，按真实风险评估而非针对某款特定容器图像堆砌硬编码特例。
- **卷、网络与挂载限制**：禁止未经管理的顶层 `external` 全局资源接入，命名卷按编排栈命名空间附带归属标签隔离，绑定挂载限定在数据池常规业务目录内。

### 2.3 宿主级模式的风险自知
一旦机主用 `root SSH` 明确授权了诸如挂载 `/var/run/docker.sock`、`privileged: true` 或敏感宿主机父目录的能力，运行起来的容器在系统层客观上可能接近 root 控制力——项目负责如实提示风险及不主动破坏系统，**不谎称在此模式下仍能限制容器内部行为**。

## 3. 编排提交一致性与生命周期

- **定义文件提交 vs 外部 Docker 资源**：同一栈部署串行加锁互斥，更新现有栈先暂存候选，确认引擎部署成功后才原子切换正式 `compose.yaml`（重启不丢未确认现场）。不过一旦中途出错，引擎可能已拉起部分容器或建了网络，项目只如实保存状态交由机主复核，不假称已具备整套跨容器事务回滚能力。
- **独立单容器原地升级与备份清理**：`POST /api/containers/upgrade` 仅面向独立业务容器（硬拦截 `miot_central`、`com.xiaomi-nas-plugin-hub.managed=true` / `io.xiaomi.pluginhub.managed=true` 托管容器与带 `com.docker.compose.project` 标签的编排容器）。对已具备高权限挂载或能力的存量容器沿用原配置时须经前端风险与数据非回滚确认（`confirmHighRiskUpgrade: true`），不强制重新申请 `root SSH`；所有备份移除与失败回滚销毁容器固定使用 `v=0` 保留挂载卷与旧镜像，并在服务意外中断后交由机主显式选择回滚或保留。
- **插件生命周期与资产归属**：默认卸载保留 `/data/backup/plugins/dockerctl/state/`、`/data/backup/plugins/dockerctl/compose/` 与 `/data/plugin/dockerctl/bin/`；`--clean-config` 仅清 `state/`；只有机主明确启用第二档 `--clean-all` 才会连同 `compose/` 与受管二进制一并清理；**所有情况绝不删除用户的业务容器、镜像、卷、网络或 `/nas/pool0` 数据**。

## 4. 受管 Compose 二进制信任与宿主机网络红线

- 仓库不内嵌 `docker-compose` 二进制。线上拉取至 `/data/plugin/dockerctl/bin/docker-compose` 时强制校验 HTTPS、系统 CA、防跳转/SSRF、目标架构（如 AArch64）及最小可执行性后再原子落盘。三档来源边界如下：

| 二进制来源 | 摘要来源标识 (`digestTrustSource`) | 所需授权模式 | 信任与校验约束 |
| :--- | :--- | :--- | :--- |
| GitHub 官方源、DaoCloud 加速源或匹配官方锁定 SHA-256 的自定义源 | `official_trusted` | 普通编排模式 | 以仓库固化的官方 SHA-256 校验，无需宿主级权限 |
| 用户自定义的 HTTPS 源（带自填 64 位 SHA-256） | `host_privileged_user_sha256` | 宿主级权限模式 + `confirmHostPrivilege: true` | 仅确保传输与给定摘要一致，无法证明来源可靠 |
| 用户自定义的 HTTPS 源（留空 SHA-256，实为非官方） | `host_privileged_recorded_sha256` | 宿主级权限模式 + `confirmHostPrivilege: true` + `confirmedSha256` | 先落盘算出实测摘要经 `409` 返回 `actualSha256`；二次带 `confirmedSha256` 重下载完全吻合后方才生效，此前禁止跑 `version` |

- 默认安装时，NAS 会并发试读 GitHub 官方源与 DaoCloud 加速源上同一版本的 ARM64 二进制，优先采用最快返回有效样本的源，并在下载失败或摘要不匹配时自动回退至另一候选源；若指定自定义 HTTPS 地址，则仅从该地址下载。
- **全链路摘要校验**：无论首次落盘还是每次探测执行（`_verify_managed_compose_binary`），都会实时复核磁盘文件 SHA-256 且绝不在不匹配时偷偷改写元数据；撤销宿主权限后，对依赖宿主级授权的非官方摘要引擎立即拒绝探测与跑任务（`403 COMPOSE_ENGINE_UNTRUSTED`），匹配官方锁定摘要的受管引擎仍按普通模式正常使用。系统原生 Compose 插件同样校验 `root` 属主且无组/全局可写权限后以绝对路径直接拉起，绕开插件扫描目录。
- **不动宿主机防火墙/NAT**：即便固件 `dockerd` 以 `"iptables": false` 运行导致默认容器无法联网，`dockerctl` 也绝不擅自写入宿主机 `iptables` / NAT；可选出网 NAT 由独立的显式授权机制控制（详见 [`../../docs/RUNTIME_CONSTRAINTS.md`](../../docs/RUNTIME_CONSTRAINTS.md)）。
