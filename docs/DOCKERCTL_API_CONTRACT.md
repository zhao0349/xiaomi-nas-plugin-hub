# Docker 控制台后端与 API

`dockerctl` 负责管理本机 Docker 容器、镜像、卷与网络，并承接 Compose 引擎的摘要校验安装与编排栈部署。工作台进入时先获取总览，提交耗时操作后则按返回的任务 ID 轮询进度；需要注意 Compose 安装源指向可执行二进制，而镜像拉取使用 Docker 镜像引用，两者分别遵循不同的输入与校验规则。

## 入口与认证

下表所有路径均相对当前工作台 HTML 的 `plugin-base-path`（例如局域网入口为 `/apps/dockerctl/api/overview`，从小米客户端社区市场或固定入口打开时沿用页面注入的前缀）。业务 `GET` 使用 `X-Dockerctl-Session` 或 `xiaomi_dockerctl_session` Cookie（受控可信入口也可在首次只读请求时建立会话）；`POST` 则须同时校验同源、JSON 请求体及来自页面 `csrf-token` 的 `X-CSRF-Token`。成功响应包含 `ok: true`，业务错误通常返回 `ok: false, errorCode, error`。

## 总览、镜像与容器

| 方法与路径 | 输入 | 成功响应（省略 `ok`） |
| --- | --- | --- |
| GET `/healthz`、GET `/api/health` | 无，探活 | `service:"xiaomi-dockerctl"` |
| GET `/api/overview` | 可选查询 `sort` | `containers, images, volumes, networks, composeStacks, unconfirmedComposeDeployments, pendingContainerUpgrades, composeEngine, hostPrivilege, operations` |
| GET `/api/images` | 可选查询 `sort` | `images[]`。排序可选 `pulled_desc`（默认）、`pulled_asc`、`created_desc` |
| POST `/api/images/pull` | `{image, waitTimeoutSec?}`，如 `{"image":"lscr.io/linuxserver/transmission:latest","waitTimeoutSec":0.4}` | 已完成时返回 `pulledImage, images, operationId, operationStatus`；后台执行时返回 202 |
| POST `/api/images/remove` | `{image}` | `removedImage, images` |
| GET `/api/containers/logs` | 查询 `id`，可选 `tail`、`timestamps`（`0/1/true/false`）、`since`（RFC3339 时间、Unix 时间戳或相对时长，禁止前导 `-`） | `containerId, logs, truncated, fetchedAt`。默认 200 行，整数收敛到 1–500；开启 `timestamps` 时传 `--timestamps`，提供 `since` 时传 `--since`；返回 stdout 和 stderr 合并后的末尾最多 65,536 个字符，`truncated` 标示是否发生截断，`fetchedAt` 为 UTC RFC3339 时间 |
| POST `/api/containers/action` | `{id?, ids?, action, confirmProtectedRestart?}`。`action` 为 `start/stop/restart/remove`，合计 1–32 个容器标识 | `action, targets, containers` |
| POST `/api/containers/restart-policy` | `{id, restartPolicy}`。策略为 `no/always/unless-stopped/on-failure` | `containerId, restartPolicy` |
| POST `/api/containers/resources` | `{id, cpuLimitCores?, memoryLimitBytes?}`。`cpuLimitCores` 为 `0/null` 表示不限制，否则 `0.05–128`；`memoryLimitBytes` 为 `0/null` 表示不限制，否则 `16 MiB–1 TiB` | `containerId, containerName, cpuLimitCores, memoryLimitBytes, containers` |
| POST `/api/containers/create` | `{name, image, restartPolicy?, network?, ports?, mounts?, env?, cpuLimitCores?, memoryLimitBytes?, privileged?, devices?, start?, confirmHostPrivilege?}` | `containerId, fullContainerId, name, image, started, containers` |
| GET `/api/containers/config` | 查询 `id`（仅限独立单容器） | `containerId, containerName, config`（标准化可导出/可复用 JSON 配置，剔除临时运行时 ID 与守护进程元数据） |
| POST `/api/containers/recreate` | `{id, image, restartPolicy?, network?, ports?, mounts?, env?, cpuLimitCores?, memoryLimitBytes?, privileged?, devices?, confirmHostPrivilege?}` | `containerName, oldContainerId, newContainerId, recreated, healthVerificationMode, healthVerificationSummary, containers` |
| POST `/api/containers/upgrade` | `{id, targetImage?, confirmHighRiskUpgrade?, forceRecreate?, waitTimeoutSec?}` | 同步完成返回 `containerName, oldContainerId, newContainerId, upToDate, recreated, oldImageRetained, healthVerificationMode, healthVerificationSummary, containers, operationId, operationStatus`；后台执行时返回 202 |
| POST `/api/containers/upgrade/recover` | `{transactionId, action, confirmedState?}`。`action` 为 `rollback` 或 `finalize` | `transactionId, action, containerName`；附 `pendingContainerUpgrades, containers`，已恢复但刷新失败时省略未能读取的列表 |

`containers[]` 包含 `id, name, image, state, statusText, ports, cpuPercent, memoryText, cpuLimitCores, memoryLimitBytes, restartPolicy, protectedSystem, composeProject, managedByHub, upgradeSupported, upgradeDisabledReason`。`images[]` 包含 `id, repository, tag, sizeText, pulledAtMs, createdAtMs, pulledAtLabel, createdAtLabel, inUse`。带 `Ms` 后缀的时间戳单位为毫秒。`image` 传给 NAS 上的 Docker CLI，由守护进程按 registry、仓库和标签或摘要解析。拉取可受 NAS 到相应仓库的网络连通性影响。

原厂 `miot_central` 的保护同样适用于容器 ID。停止、删除、修改资源限制、导出配置、重建及创建同名容器均返回 `403 PROTECTED_CONTAINER`；重启需机主明确确认并提交 `confirmProtectedRestart:true`，重启策略只允许设置为 `always`。

### 单容器创建、动态资源限制、配置导出与事务性编辑重建

- **创建与宿主级隔离边界**：`POST /api/containers/create` 与 `POST /api/containers/recreate` 均强制通过本机 Docker Engine API 创建并校验所有参数。任何模式下均禁止挂载 `/data/docker` 与 `/nas/pool0/*/bak`（`403 PROTECTED_HOST_PATH_DENIED`）。普通隔离模式下默认拒绝 `privileged`、`networkMode: "host"`、`devices` 直通及 `/nas/pool0/<owner>/data` 之外的宿主机路径挂载；仅在 `root SSH` 宿主级模式为 `ENABLED` 时放行，且首次提交返回 `409 HOST_PRIVILEGE_CONFIRM_REQUIRED`（`actionKind` 为 `container_create` 或 `container_recreate`），待前端确认并传回 `confirmHostPrivilege: true` 后执行。
- **动态资源限制**：`POST /api/containers/resources` 通过定参 `shell=False` 调用 `docker update --cpus --memory --memory-swap` 原地更新独立容器 CPU 与内存上限（传 `0` 清除上限），无需重启容器；参数超界返回 `400 INVALID_RESOURCE_LIMIT`。
- **配置导出与事务性重建**：`GET /api/containers/config` 与 `POST /api/containers/recreate` 均拦截原厂 `miot_central`（`403 PROTECTED_CONTAINER`）、Hub 托管插件容器（`403 MANAGED_PLUGIN_CONTAINER`）及 Compose 编排容器（`409 COMPOSE_CONTAINER_UNSUPPORTED`）。重建时先停止并备份重命名旧容器，按新配置创建并执行健康/稳定性核验；失败时自动删除失败新容器（固定 `v=0` 保留匿名卷）、恢复备份旧容器并返回 `502 CONTAINER_RECREATE_ROLLED_BACK`。

### 单容器原地升级与中断恢复边界

- **适用范围拦截**：原厂 `miot_central`（`403 PROTECTED_CONTAINER`）和由 Hub 托管的插件容器（带 `com.xiaomi-nas-plugin-hub.managed=true` 或 `io.xiaomi.pluginhub.managed=true`，`403 MANAGED_PLUGIN_CONTAINER`）禁止通过通用容器控制台升级；带 `com.docker.compose.project` 标签的编排容器（`409 COMPOSE_CONTAINER_UNSUPPORTED`）须前往「Compose 编排」页更新。
- **高权限与非回滚提示**：若待升级容器已启用 `privileged`、宿主机命名空间、设备直通、非常规内核能力或敏感宿主机挂载（例如 `/var/run/docker.sock`），服务端先返回 `409 UPGRADE_HIGH_RISK_CONFIRM_REQUIRED`（含 `findings, warning, volumeWarning`），前端经用户勾选确认后传回 `confirmHighRiskUpgrade: true` 即可沿用原配置重建，不强制重新申请 `root SSH` 宿主级模式；同时明确提示自动回滚仅恢复旧容器与旧镜像，不会回滚已写入挂载卷的数据变更。
- **配置保留、健康核验与回滚**：拉取目标镜像后若摘要未变且未传 `forceRecreate: true`，直接跳过停机重建并返 `upToDate: true`。确需重建时通过本机 `/var/run/docker.sock`（Docker Engine API `v1.41`）在停止并备份重命名旧容器（`<name>-upgrade-bak-<shortId>`）后按原配置、挂载卷与多网络拓扑重建并保留旧镜像；原运行中的容器若定义了 `HEALTHCHECK`，则按 `clamp(StartPeriod + Interval × Retries, 60, 600)` 秒等待 `healthy`；若镜像未定义 `HEALTHCHECK`，则观测 15 秒无退出或重启后诚实报告“仅核验 15 秒进程稳定运行”。核验失败或超时自动删除失败新容器、恢复备份容器名并重新拉起（`502 CONTAINER_UPGRADE_ROLLED_BACK`）；删除容器均固定传入 `v=0` 以免误删匿名卷。
- **中断事务恢复**：每步变更均先持久化私有 `0600` 事务文件至 `/data/backup/plugins/dockerctl/state/container-upgrades/`；若 `xiaomi-dockerctl.service` 在升级中途重启，总览通过 `pendingContainerUpgrades[]` 暴露未完成事务而不擅自自动回滚，由机主通过 `POST /api/containers/upgrade/recover` 显式选择 `rollback`（恢复备份旧容器）或 `finalize`（确认保留新容器并清理备份）。保留状态与升级前不符的新容器时，须按界面展示的实际状态传入 `confirmedState`；删除旧备份前重新核验，不符则返回 409 并保留备份。若暂时无法查询容器状态，该事务保留在列表中并标记 `inspectUnknown: true`，恢复按钮禁用；刷新后重新判断。

## 卷与网络

| 方法与路径 | 输入 | 成功响应（省略 `ok`） |
| --- | --- | --- |
| GET `/api/volumes`、GET `/api/networks` | 无 | 对应的 `volumes[]` 或 `networks[]` |
| POST `/api/volumes/create` | `{name}` | `volume, volumes` |
| POST `/api/volumes/remove` | `{name}` | `removed, volumes` |
| POST `/api/networks/create` | `{name, driver?, subnet?, gateway?, internal?}`。仅支持 `bridge`；`subnet` 为 IPv4 CIDR，指定网关时必须位于所给子网内 | `network, networks` |
| POST `/api/networks/remove` | `{name}` 或 `{id}`，二选一，ID 使用列表中的完整值 | `removed, networks` |

两类资源均返回 `name, driver, scope, inUse, containers, protected, protectedReason`。卷另有 `mountpoint, createdAt, labels`，网络另有 `id, subnet, gateway, internal`。占用清单包含已停止的容器。资源仍被占用时删除返回 409；连接原厂受保护容器的资源和内置系统网络受保护。若有同名网络，以完整 ID 重试。

## Compose 引擎与编排栈

| 方法与路径 | 输入 | 成功响应（省略 `ok`） |
| --- | --- | --- |
| GET `/api/compose/engine` | 无 | `composeEngine`，含 `available, source, version, binaryPath, managedInstalled, managedTrusted, managedDigestTrustSource, managedUntrustedReason, managedRequiresHostPrivilege, canUninstallManaged, managedBinaryPath, defaultRelease` 等 |
| POST `/api/compose/engine/install` | `{sourceMode?, url?, sha256?, waitTimeoutSec?, confirmHostPrivilege?, confirmedSha256?}`。默认安装可发 `{}`；自定义模式传 `sourceMode:"custom"` 和 HTTPS `url` | `composeEngine, installedVersion, sha256, digestTrustSource, bytes, operationId, operationStatus`，或 202 |
| POST `/api/compose/engine/uninstall` | `{}` | `removed, composeEngine`。卸载对象是插件管理的引擎 |
| GET `/api/compose/stack` | 查询参数 `name`（必填栈名）、`reveal`（可选 `1` 或 `true` 以明文返回密钥类变量，默认脱敏） | `stack, yaml, hasSourceYaml, pendingUpdate, candidateYaml?, env` |
| POST `/api/compose/up` | `{stackName, yaml, env?, waitTimeoutSec?, confirmHostPrivilege?}`。`yaml` 是编排文本，`env` 可为键值对象或 `{key, value, keepExisting?}[]`；栈名归一为小写，长 2–64 个字符，以字母或数字开头，可含 `-` 和 `_` | `stackName, composeStacks, operationId, operationStatus`，或 202 |
| POST `/api/compose/action` | `{stackName, action}`，`action` 为 `start / stop / restart`（仅作用于既有容器，不重建已移除容器；清理保留配置后的空栈需通过 `POST /api/compose/up` 重新部署） | `stackName, action, composeStacks, containers` |
| POST `/api/compose/pull` | `{stackName, waitTimeoutSec?, confirmHostPrivilege?}`。拉取镜像前重新按本栈 `.env` 审计编排配置 | `stackName, composeStacks, operationId, operationStatus`，或 202 |
| POST `/api/compose/down` | `{stackName, removeConfig?, waitTimeoutSec?}`。仅停止并移除编排容器与网络，绝不传递 `--volumes`；`removeConfig:true` 时额外删除已保存配置与 `.env` | `stackName, removedConfig, composeStacks, operationId, operationStatus`，或 202 |

`composeEngine.source` 依现场探测结果返回 `native_plugin`、`managed_binary`、`external_binary` 或 `missing`，而 `defaultRelease` 给出当前锁定的 `version, url, sha256`。默认安装时，NAS 会在 8 秒窗口内并发试读 GitHub 与 DaoCloud 上同一 ARM64 文件的前 256 KiB，优先选择最快返回有效样本的源，并在下载失败或摘要不符时自动回退至另一候选源；传入自定义 `url` 时则仅从该地址下载。任何来源的完整文件都必须通过架构与 SHA-256 校验。

`composeStacks[]` 列出已有正式配置的编排栈（含 `name, updatedAt` Unix 秒、`status` 为 `running / partial / stopped / empty`、`serviceCount, runningCount, totalCount, hasEnv, envCount, containers[]`；存在待确认更新时带 `pendingUpdate: true`），`unconfirmedComposeDeployments[]` 则列出 `name, updatedAt, kind`（`create / update`）。部署时后端会保留用户原始模板 `compose.source.yaml` 与仅本栈可见的 `0600` 权限 `.env` 文件，并在安全审计前严格按本栈 `.env` 展开 `${VAR}`、`${VAR:-default}` 与 `${VAR-default}`（拒绝未定义变量、宿主机环境读取、裸 `$VAR` 及外部 `env_file`），随后将展开后的字面量 `$` 转义为 `$$` 写入规范化 `compose.yaml`。一旦部署失败或服务中途重启，应核对这些状态条目与实际容器（尤其是容器已由引擎拉起但正式配置尚未写盘的情况）。

## 耗时任务与历史

| 方法与路径 | 返回内容 | 使用时机 |
| --- | --- | --- |
| GET `/api/operations?id=<operationId>` | 单个任务的字段位于 JSON 顶层。成功详情可含 `result`，失败或中断含 `errorCode, error`，可带 `errorStatus` 及权限确认详情 | 提交得到 202，或冲突响应给出 `activeOperation` 时，按该 ID 跟踪到终态 |
| GET `/api/operations` | `operations[]`，按新到旧列出后端保留的任务摘要 | 查看历史。运行时最多保留 64 条已结束任务，活动任务单独保留 |

`pull_image`、`container_upgrade`、`compose_up`、`compose_pull`、`compose_down` 与 `compose_engine_install` 均支持以 `waitTimeoutSec` 指定本次 HTTP 同步等待上限（`0` 表示立即异步返回）：若任务在窗口内结束则直接返回结果或错误，超时未完则返回 `202 {ok:true, accepted:true, operationId, operationStatus, …}` 表示已受理；若提交前撞上同资源互斥锁，则会返回 `429`，若响应包含 `activeOperation.operationId`，可用该 ID 继续跟踪已有任务。

任务快照字段包括 `operationId, kind, target, resourceKey, title, operationStatus, stage, progressMode, percent, detail, startedAtMs, updatedAtMs, finishedAtMs`，其中 `queued / running` 为进行态，`succeeded / failed / interrupted` 为终态（`progressMode: "indeterminate"` 时 `percent` 为 `null`）。读取失败任务详情时 HTTP 状态码仍为 200，调用方应以 `operationStatus` 判断业务成败。

工作台在加载时从总览恢复活动任务（总览 `operations` 只返回留存记录里的活动任务、已中断任务以及最近 5 分钟内结束的任务）。前端每 `1.2` 秒轮询一次仍在跟踪的任务 ID（单次网络超时可重试，收到终态即停止跟踪；收到 `404 OPERATION_NOT_FOUND` 说明记录已过期不可查），资源列表如有更新则重新拉取总览。

## 宿主权限申请与确认

`GET /api/host-privilege` 返回 `hostPrivilege`，其中有 `state, enabled, pendingExpiresAtMs, pendingRemainingSec, enabledAtMs, expiresAtMs` 等字段，待批准时还提供机主所需的配对信息。普通模式、待批准和已授权分别对应 `DISABLED, PENDING, ENABLED`。下表所称“凭证字段”均为初始化响应中的 `challengeId, nonce, issuedAtMs`；每次交互应取用当前响应。

| POST 路径 | JSON | 成功响应（省略 `ok`） |
| --- | --- | --- |
| `/api/host-privilege/request/init`、`/api/host-privilege/revoke/init` | `{}` | `challenge`，含 `kind`、凭证字段、`expiresAtMs, ttlSec, minDelaySec` |
| `/api/host-privilege/request/confirm` | 凭证字段及 `confirmed:true` | `confirmed:true`，记录已勾选确认 |
| `/api/host-privilege/request`、`/api/host-privilege/revoke` | 凭证字段 | `hostPrivilege`。申请进入 `PENDING`，撤权进入 `DISABLED` |
| `/api/host-privilege/request/cancel`、`/api/host-privilege/revoke/cancel` | 凭证字段 | `cancelled:true`，关闭本次确认流程 |
| `/api/host-privilege/pending/cancel` | `{}` | `hostPrivilege`，撤回已提交但仍待批准的申请 |

初始化确认有效期是 300 秒，申请与撤权分别有 3 秒、1 秒最短等待。机主在独立 root SSH 终端批准后才进入 `ENABLED`，待批准申请有效期为 600 秒。已获授权后，涉及高权限能力的 Compose 操作仍可返回 `409 HOST_PRIVILEGE_CONFIRM_REQUIRED` 并附 `actionKind, findings, warning`。由用户核对当前操作，再按原参数加 `confirmHostPrivilege:true` 重提。自定义二进制未给出预期摘要时，还需用返回的 `actualSha256` 填入 `confirmedSha256`。查询后台终态时使用同一组确认字段。授权的详细边界见[宿主权限与 Compose 安全设计](../adapters/dockerctl/SECURITY.md)。

## 常见错误与运行边界

| 响应 | 含义与处理 |
| --- | --- |
| 400 `INVALID_IMAGE_REF / INVALID_CONTAINER_NAME / INVALID_RESOURCE_LIMIT / INVALID_SORT_ORDER / INVALID_STACK_NAME / INVALID_OPERATION_ID` | 修正镜像引用、容器名、资源限制、排序、栈名或任务 ID。标识优先沿用服务端返回值 |
| 403 `PROTECTED_CONTAINER / MANAGED_PLUGIN_CONTAINER / PROTECTED_VOLUME / PROTECTED_NETWORK / PROTECTED_HOST_PATH_DENIED / PRIVILEGED_CONTAINER_DENIED / HOST_NETWORK_DENIED / DEVICE_PASSTHROUGH_DENIED` | 目标受保护、由插件托管，或普通隔离模式下禁止宿主级能力。读取原因后前往对应工作台、更换目标或先申请宿主级权限 |
| 404 `IMAGE_NOT_FOUND / CONTAINER_NOT_FOUND / OPERATION_NOT_FOUND / UPGRADE_TRANSACTION_NOT_FOUND` | 分别对应缺少镜像、容器、后台任务记录或升级恢复事务不可查 |
| 409 `PORT_CONFLICT / CONTAINER_NAME_CONFLICT / VOLUME_IN_USE / NETWORK_IN_USE / PROTECTED_CONTAINER_CONFIRM_REQUIRED / HOST_PRIVILEGE_CONFIRM_REQUIRED / COMPOSE_CONTAINER_UNSUPPORTED / UPGRADE_HIGH_RISK_CONFIRM_REQUIRED / UPGRADE_PENDING_RECOVERY` | 根据冲突处理端口、重名、占用、重启或高风险/宿主权限确认、Compose 栈归属，或先处理待恢复升级事务 |
| 429 `PULL_IN_PROGRESS / COMPOSE_ENGINE_BUSY` | 镜像拉取、容器升级与 Compose 部署共享并发限制，引擎安装与卸载另有互斥。按响应恢复进度卡 |
| `DAEMON_UNAVAILABLE / PULL_TIMEOUT / CONTAINER_UPGRADE_ROLLED_BACK / CONTAINER_RECREATE_ROLLED_BACK / COMPOSE_DOWNLOAD_FAILED / COMPOSE_SHA256_MISMATCH` | 检查 NAS Docker 服务、仓库连通性或升级/重建失败自动回滚后的旧容器状态与卷数据边界 |

`xiaomi-dockerctl.service` 通过 `/run/xiaomi-dockerctl/http.sock` 提供业务 API，回环端口 `9302` 用于探活。程序位于 `/data/plugin/dockerctl/current`，受管引擎位于 `/data/plugin/dockerctl/bin`，状态与栈配置分别位于 `/data/backup/plugins/dockerctl/state` 和 `/data/backup/plugins/dockerctl/compose`。

接口行为见 [Docker 后端](../hub/services/dockerctl_service.py)和[后端测试](../tests/test_dockerctl_backend.py)。RP05 实机覆盖与边界见[验收基线](VALIDATION.md#rp05-实机覆盖与边界)。
