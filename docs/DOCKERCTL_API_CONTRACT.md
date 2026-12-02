# Docker 控制台后端与 API

`dockerctl` 管理本机 Docker 容器、镜像、卷与网络，并负责校验、安装 Compose 引擎和部署编排栈。工作台首次进入时取总览，提交耗时操作后按任务 ID 查询进度。Compose 的安装源指向可执行文件，镜像拉取使用 Docker 镜像引用，两者有各自的输入和校验规则。

## 入口与认证

下表路径均相对当前工作台 HTML 的 `plugin-base-path`。例如 LAN 入口可请求 `/apps/dockerctl/api/overview`。从官方客户端的社区市场或固定投影进入时，沿用页面提供的前缀。工作台的业务 GET 使用 `X-Dockerctl-Session` 或 `xiaomi_dockerctl_session` Cookie。已认证的受信入口也可为首次只读请求建立会话。POST 还需要同源请求、JSON 对象与 `X-CSRF-Token`，令牌取自本页 `session-token`、`csrf-token`。成功 JSON 含 `ok:true`，业务错误通常含 `ok:false, errorCode, error`。

## 总览、镜像与容器

| 方法与路径 | 输入 | 成功响应（省略 `ok`） |
| --- | --- | --- |
| GET `/healthz`、GET `/api/health` | 无，探活 | `service:"xiaomi-dockerctl"` |
| GET `/api/overview` | 可选查询 `sort` | `containers, images, volumes, networks, composeStacks, unconfirmedComposeDeployments, composeEngine, hostPrivilege, operations` |
| GET `/api/images` | 可选查询 `sort` | `images[]`。排序可选 `pulled_desc`（默认）、`pulled_asc`、`created_desc` |
| POST `/api/images/pull` | `{image, waitTimeoutSec?}`，如 `{"image":"lscr.io/linuxserver/transmission:latest","waitTimeoutSec":0.4}` | 已完成时返回 `pulledImage, images, operationId, operationStatus`；后台执行时返回 202 |
| POST `/api/images/remove` | `{image}` | `removedImage, images` |
| GET `/api/containers/logs` | 查询 `id`，可选 `tail` | `containerId, logs`。默认 200 行，整数收敛到 1–500；返回 stdout 和 stderr 合并后的末尾最多 65,536 个字符 |
| POST `/api/containers/action` | `{id?, ids?, action, confirmProtectedRestart?}`。`action` 为 `start/stop/restart/remove`，合计 1–32 个容器标识 | `action, targets, containers` |
| POST `/api/containers/restart-policy` | `{id, restartPolicy}`。策略为 `no/always/unless-stopped/on-failure` | `containerId, restartPolicy` |

`containers[]` 包含 `id, fullId, name, image, state, statusText, ports, cpuPercent, memoryText, restartPolicy, protectedSystem`。`images[]` 包含 `id, repository, tag, sizeText, pulledAtMs, createdAtMs, pulledAtLabel, createdAtLabel, inUse`。带 `Ms` 后缀的时间戳单位为毫秒。`image` 传给 NAS 上的 Docker CLI，由守护进程按 registry、仓库和标签或摘要解析。拉取可受 NAS 到相应仓库的网络连通性影响。

原厂 `miot_central` 的保护同样适用于容器 ID。停止和删除受保护容器会返回 403；重启需机主明确确认并提交 `confirmProtectedRestart:true`，重启策略只允许设置为 `always`。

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
| POST `/api/compose/up` | `{stackName, yaml, waitTimeoutSec?, confirmHostPrivilege?}`。`yaml` 是编排文本，栈名归一为小写，长 2–64 个字符，以字母或数字开头，可含 `-` 和 `_` | `stackName, composeStacks, operationId, operationStatus`，或 202 |

`composeEngine.source` 依实际探测返回 `native_plugin`、`managed_binary`、`external_binary` 或 `missing`。`defaultRelease` 给出当前锁定版的 `version, url, sha256`。默认安装时，NAS 并行探测 GitHub 与 DaoCloud 上同一 ARM64 文件的前 256 KiB，探测窗口为 8 秒。优先选取最快完成有效样本的源；下载失败或摘要不符时尝试下一候选。填写 `url` 后只访问该自定义源。完整文件须通过架构和摘要校验。

`composeStacks[]` 列出已有正式配置的栈，含 `name, updatedAt`（Unix 秒），有待确认更新时可带 `pendingUpdate:true`。`unconfirmedComposeDeployments[]` 提供 `name, updatedAt, kind`（`create/update`）。部署失败或中途重启后应同时核对这些条目和实际容器，尤其是 Docker 已执行启动而正式配置写入失败的情况。

## 耗时任务与历史

| 方法与路径 | 返回内容 | 使用时机 |
| --- | --- | --- |
| GET `/api/operations?id=<operationId>` | 单个任务的字段位于 JSON 顶层。成功详情可含 `result`，失败或中断含 `errorCode, error`，可带 `errorStatus` 及权限确认详情 | 提交得到 202，或冲突响应给出 `activeOperation` 时，按该 ID 跟踪到终态 |
| GET `/api/operations` | `operations[]`，按新到旧列出后端保留的任务摘要 | 查看历史。运行时最多保留 64 条已结束任务，活动任务单独保留 |

`pull_image, compose_up, compose_engine_install` 均可用 `waitTimeoutSec` 限制此次 HTTP 等待时间，`0` 表示不等待。任务在等待期完成时直接返回业务结果或错误；否则返回 `202 {ok:true, accepted:true, operationId, operationStatus, …}`。202 表示已受理。提交前发生互斥冲突可能返回 429，已有任务可通过响应里的 `activeOperation.operationId` 继续跟踪。

任务快照包含 `operationId, kind, target, resourceKey, title, operationStatus, stage, progressMode, percent, detail, startedAtMs, updatedAtMs, finishedAtMs`。`queued/running` 表示活动，`succeeded/failed/interrupted` 为终态。`progressMode:"indeterminate"` 时 `percent` 为 `null`。读取失败任务详情也可得到 HTTP 200，业务结论以 `operationStatus` 为准。

工作台从总览恢复活动任务。总览的 `operations` 只含保留记录中的活动任务、已中断任务和最近 5 分钟结束的任务。页面每轮间隔约 1.2 秒，并发查询仍在跟踪的 ID；单次超时可再试，收到终态即停止查询该 ID。`404 OPERATION_NOT_FOUND` 表示这条记录已不可查。刷新镜像、栈等资源时重新读取总览。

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
| 400 `INVALID_IMAGE_REF / INVALID_SORT_ORDER / INVALID_STACK_NAME / INVALID_OPERATION_ID` | 修正镜像引用、排序、栈名或任务 ID。标识优先沿用服务端返回值 |
| 403 `PROTECTED_CONTAINER / PROTECTED_VOLUME / PROTECTED_NETWORK / PROTECTED_HOST_PATH_DENIED` | 目标受保护。读取占用和保护原因后重新选择目标 |
| 404 `IMAGE_NOT_FOUND / OPERATION_NOT_FOUND` | 分别对应仓库缺少镜像、后台任务记录不可查 |
| 409 `PORT_CONFLICT / VOLUME_IN_USE / NETWORK_IN_USE / PROTECTED_CONTAINER_CONFIRM_REQUIRED` | 根据冲突处理端口、占用关系或重启确认。资源创建同名也会返回 409 |
| 429 `PULL_IN_PROGRESS / COMPOSE_ENGINE_BUSY` | 拉取与部署共享并发限制，引擎安装与卸载另有互斥。按响应恢复进度卡 |
| `DAEMON_UNAVAILABLE / PULL_TIMEOUT / COMPOSE_DOWNLOAD_FAILED / COMPOSE_SHA256_MISMATCH` | 检查 NAS 上的 Docker 服务、仓库连通性或下载文件完整性。业务错误信息区分网络、校验和部署阶段 |

`xiaomi-dockerctl.service` 通过 `/run/xiaomi-dockerctl/http.sock` 提供业务 API，回环端口 `9302` 用于探活。程序位于 `/data/plugin/dockerctl/current`，受管引擎位于 `/data/plugin/dockerctl/bin`，状态与栈配置分别位于 `/data/backup/plugins/dockerctl/state` 和 `/data/backup/plugins/dockerctl/compose`。

RP05 固件 `1.0.10.499` 的官方 Windows 客户端已验证 `1.0.0-hub.5` 的真实镜像拉取、按 ID 查询至成功与终态停询。NAS 上以临时安装目录验证了默认选源，经 DaoCloud 下载 v2.40.3 并通过摘要校验。该版本的客户端与下载验证见 [PR #68 的验收说明](https://github.com/zhao0349/xiaomi-nas-plugin-hub/pull/68)。完整历史和五分钟边界另由本地 HTTP 集成测试覆盖。卷、网络与机主授权的既有实机记录见[验收基线](VALIDATION.md)。接口实现及回归用例见[Docker 后端](../hub/services/dockerctl_service.py)和[后端测试](../tests/test_dockerctl_backend.py)。
