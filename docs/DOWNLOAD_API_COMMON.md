# 下载工作台公共 API

[Motrix](MOTRIX_API_CONTRACT.md) 与 [qBittorrent](QBITTORRENT_API_CONTRACT.md) 共用同一套工作台 HTTP 路由，但各自维护独立的会话、任务、配置及受管引擎操作历史。下表所有路径均相对当前工作台 HTML 注入的 `plugin-base-path`，调用方直接读取同页提供的 `session-token` 与 `csrf-token`（经局域网进入时还需具备有效的 Hub 登录会话）。

业务 `GET` 请求使用对应插件的会话头或 Cookie（经后端鉴权的可信代理也可在首次只读请求时建立会话）；`POST` 请求则须在已有会话的基础上同时校验来源、JSON 对象与 `X-CSRF-Token`。所有成功响应均包含 `ok: true`，业务错误通常返回 `ok: false, errorCode, error`（下表仅列出各接口额外的成功字段）。

`GET /healthz` 返回 `{ok:true, service:"xiaomi-<插件 ID>"}` 仅用于探测服务存活；正式安装下的回环探活端口一律拒绝业务 API 请求。

## 下载任务、目录与限速

| 方法与路径 | 输入 | 成功结果 |
| --- | --- | --- |
| GET `/api/status` 或 GET `/api/tasks` | 查询 `filter=all\|downloading\|completed\|stopped`，默认 `all` | 同一份对象，含 `providerId, poolReady, speedLimits, speedSchedule, activeSpeedMode, effectiveSpeedLimits, scheduledSpeedMode, scheduledSpeedLimits, speedScheduleSyncStatus, speedScheduleError, tasks, totalCount, orphanTasks, directories, operations`。按 `category` 筛选 `tasks`，`totalCount` 始终是全部本地任务数；仅支持引擎任务列举的驱动会在存在未登记残留任务时返回非空 `orphanTasks`。`activeSpeedMode` 与 `effectiveSpeedLimits` 表示引擎当前已确认生效的模式与速率（重启后首次定时限速尚未确认下发或首次下发失败时分别为 `"unknown"` 与 `null`），`scheduledSpeedMode` 与 `scheduledSpeedLimits` 表示按当前 NAS 本地时间计算出的计划目标；跨时段下发失败时 `speedScheduleSyncStatus` 为 `error` 并附带 `speedScheduleError`，不会将未确认的目标速率或默认限速宣称为已生效。 |
| GET `/api/directories` | 可选查询 `parent`，默认机主数据根 | `directories: string[]`。可访问时包括当前父目录及其可选的直接子目录，目录项是完整逻辑路径。 |
| POST `/api/directories/mkdir` | `{parentPath?, name}`，省略父目录使用机主数据根；`name` 为单级目录名 | `path, directories`，分别为创建的目录和刷新的父目录列表。 |
| POST `/api/tasks` | `{sourceUri, savePath}`。插件支持的链接类型见各自文档 | `task`，其中 `id` 是后续动作使用的工作台任务 ID。 |
| POST `/api/tasks/batch` | `{sourceUris: string[], savePath}`。单次 1–50 条链接，请求体上限 256 KiB | `createdCount, failedCount, tasks, results`。逐条执行链接校验与入队，单条失败不回滚其余已成功任务；`results` 每项包含 `index, sourceUri, ok` 及 `task` 或 `error, errorCode`。 |
| POST `/api/tasks/torrent` | `{torrents: [{filename, contentBase64}], savePath}`。单次 1–50 个 `.torrent` 文件，单文件上限 2 MiB、总请求体上限 16 MiB | `createdCount, failedCount, tasks, results`。服务端对每个文件执行深度受限的 bencode 校验并提取 v1 `info_hash`；`results` 按输入顺序返回 `index, filename, ok` 及 `task` 或 `error, errorCode`，调用方应按 `index` 关联本地文件条目而非仅按文件名匹配。 |
| POST `/api/tasks/action` | `{taskId, action, deleteWithFiles?, expectedCompleted?}`。动作支持 `pause, resume, verify_complete, delete`。删文件标志为布尔值，默认 `false` | 前三种返回 `task`。删除返回 `deletedTaskId`；取消或清理延后时附带 `deferredEngineCancel` 或 `deferredFileCleanup`。若请求删文件，但本次已确定只移除记录，则附带 `fileCleanupSkipped: true`，即使引擎取消仍在排队也不再清理文件。立即清理时若有文件无法核验而被保留，`unverifiedFilesKept` 给出数量。 |
| POST `/api/tasks/bulk-action` | `{taskIds: string[], action}`。单次 1–50 个任务 ID，动作仅支持 `pause` 或 `resume` | `action, succeededCount, failedCount, tasks, results`。按去重后的 `taskIds` 逐项执行，单条失败不影响其余任务。 |
| POST `/api/tasks/orphans/clear` | `{deleteTempFiles?}`。布尔值，默认 `false` | 返回 `clearedCount, cleanedFilesCount, tempCleanupSkipped, orphanTasks`。清除引擎中未登记的历史残留任务，并在传入 `deleteTempFiles: true` 且环境安全时一并清理未完成临时分片，同时保留已完成与原有文件。 |
| POST `/api/limits` | `{downloadLimitMib?, uploadLimitMib?}`。整数 MiB/s，下载 5–500、上传 1–200。省略的方向沿用现值 | `speedLimits: {downloadLimitMib, uploadLimitMib}`。服务保存默认全局限速；当前处于默认时段时立即提交给引擎，处于备用限速时段时仅保存默认值、不覆盖当前生效的备用限速。 |
| POST `/api/limits/schedule` | `{enabled: boolean, altDownloadLimitMib, altUploadLimitMib, windows: [{day, startHour, endHour}]}`。备用下载 5–500、上传 1–200；`day` 为 `0`（周一）至 `6`（周日），`0 <= startHour < endHour <= 24`，最多 168 条时间窗 | `speedSchedule, activeSpeedMode, effectiveSpeedLimits, scheduledSpeedMode, scheduledSpeedLimits, speedScheduleSyncStatus, speedScheduleError`。**时间语义**：所有时间窗均按 **NAS 宿主机本地时间**（`time.localtime`）判定，与浏览器所在时区无关；启用后后台调谐器在跨整点时段边界时自动切换并下发引擎，服务重启后按当前 NAS 本地时间重新应用。 |

任务字段包括 `id, name, sourceUri, savePath, status, category, engineStatus, percent, serverConfirmedCompleted, totalBytes, downloadedBytes, sizeText, downloadedSizeText, downloadSpeedText, uploadSpeedText, etaText, errorMessage, peersText`。进度是百分数，两个字节数字段以 B 计；`engineStatus` 是引擎报告的状态，可能为空。任务由当前插件登记，列表不用于枚举引擎中的任意外部任务。

| 用户看到的状态 | 判定 |
| --- | --- |
| 下载中 | 新接单通常为 `transferring`。从已有状态读出的任务也可能是 `queued`。 |
| 等待落盘确认 | `confirming` 仍属 `downloading`。即使显示 100%，也要等引擎确认和 NAS 上的文件核验。 |
| 已完成 | `status=completed, category=completed, serverConfirmedCompleted=true`。服务核对引擎选中文件的清单、目录归属、普通文件大小和总字节数，并排除任务开始前已有且未变化的文件。手动 `verify_complete` 使用相同条件。 |
| 已停止或异常 | `status=paused` 或 `error`，归入 `stopped`；错误原因见 `errorMessage`。可恢复时使用 `resume`。 |

下载源限 2048 字符。磁力链须含有效的 BTIH（40 个十六进制字符或 32 个 Base32 字符）。服务检查下载主机以及磁力链提供的 Tracker、Web Seed、Peer 等附属地址，拒绝内部网络目标。相同 BTIH 重复提交可返回 409。使用目录接口返回的 `/nas/pool0/<owner>/data/…` 路径；机主备份目录、其他账户目录和本地电脑路径均在可选范围外。新建或自动创建的新目录段须符合跨平台目录命名约束（拒绝 `/ \`、控制及不可见字符、`< > : " | ? *`、以 `.` 开头的隐藏目录、首尾空白与尾随点号、Windows 保留设备名，以及超过 120 字符或 UTF-8 超过 255 字节的名称），同级存在仅大小写不同的项目时返回 409 `SUBFOLDER_CASE_CONFLICT`。

后端接口 `POST /api/tasks/action` 中的 `deleteWithFiles` 默认保持 `false` 以确保调用兼容；工作台前端在点击删除后会弹出二次确认框，针对未完成任务默认勾选「同时删除未完成的临时文件」（`deleteWithFiles: true`），针对已完成任务则默认不勾选（仅删除任务记录、保留已下载文件），两类任务均可由机主按需调整。显式传入 `deleteWithFiles: true` 时，服务根据该任务的清单、文件指纹及目录快照判断可清理项，保留原有文件及其他活动任务占用的文件。若取消或清理延后，记录可已从页面移除，后台会在引擎或数据池恢复后继续处理。

## 引擎安装、状态与资源

| 方法与路径 | 输入 | 成功结果 |
| --- | --- | --- |
| GET `/api/engine/status` | 无 | `providerId, dockerReady, dockerVersion, managedEngine, diskSpace, bridgeNat, operations`。 |
| POST `/api/engine/deploy` | `{image?, mirrorPrefix?, waitTimeoutSec?}`。空镜像使用本插件默认值。非空前缀是域名与可选路径，拼为 `<prefix>/<image>`。等待窗口默认 3 秒，显式值为有限非负秒数，最多等 30 秒 | 窗口内成功为 200，含 `operationId, operationStatus:"succeeded", image, engineStatus`。仍在后台执行为 202，含 `accepted:true` 和操作摘要。窗口内失败直接返回错误。 |
| GET `/api/engine/operations` | 省略 `id` 查本插件的保留历史；传 `?id=<operationId>` 查单项 | 列表返回 `operations`；单项直接在顶层返回操作字段，成功且仍保有详情时含 `result`。 |
| POST `/api/engine/action` | `{action:"start"}` 或 `{action:"stop"}` | `action, engineStatus`。 |
| POST `/api/engine/uninstall` | `{}` | `removed, preservedDataRoot, preservedConfigDir, engineStatus`。移除受管容器和部署元数据，保留引擎配置、机主下载目录与文件。 |
| POST `/api/engine/bridge-nat` | `{enabled:boolean, confirmNatMutation:true}`，启用和撤销均需明确确认 | `enabled, docker0Cidr, bridgeNat`。操作的是 NAS 上供 Docker 网桥出网使用的共享规则。 |

`managedEngine` 提供 `providerId, containerName, defaultImage, recommendedImages, loopbackBind, port, memoryLimit, pidsLimit, readOnlyRootFs, configDir, dataMountLogical, exists, running, status, image, ownershipVerified, canStart, canStop, canUninstall, metadataPresent, idleIoHardening`。不存在时状态为 `not_installed`。同名容器缺少本插件的受管标签时是 `external_conflict`；按钮依据服务返回的 `can*` 字段。`idleIoHardening` 只读反映当前受管部署是否已生效闲置降唤醒/减写盘策略（`profileVersion, applied, needsRedeploy, configSynced, containerHardened, summary`）；旧版存量容器不会在后台擅自重建，而是在状态与工作台面板提示按需点击「重新部署受管容器」无损切换。引擎占用与下载文件占用分别落在不同位置。部署要求数据池已就绪且能解析机主 UID/GID，默认在 `/data` 检查至少 768 MiB 可用空间。

`diskSpace` 含 `probePath, totalBytes, freeBytes, freeMiB, minRequiredMiB, sufficient, available`，探测失败时有 `error`。`bridgeNat` 含 `daemonIptablesFalse, ipForwardEnabled, docker0Cidr, masqueradeRuleActive, forwardPolicy, persistedEnabled, natNeeded, stateFilePath`。部署只探测网桥；用户单独确认变更后，后端使用探测到的私有 IPv4 网段维护 MASQUERADE 规则和共享状态文件。

引擎部署的 `operationId` 形如 `dl-op-<12位十六进制>`，与下载文件的 `taskId` 分开使用。摘要含 `kind=engine_deploy, target, resourceKey, title, operationStatus, stage, progressMode, percent, detail, createdAtMs, startedAtMs, updatedAtMs, finishedAtMs`。不定进度时 `percent=null`。部署从 `running` 进入 `succeeded` 或 `failed`；服务重启时尚在进行的操作恢复为 `interrupted`。失败与中断含 `errorCode, error`。每款插件最多保留 32 项引擎操作。`/api/status` 中的 `operations` 也指这组部署记录。

## 常见错误与调用方处理

| 错误 | 处理 |
| --- | --- |
| 401 `UNAUTHORIZED`、403 `INVALID_CSRF_TOKEN / CROSS_ORIGIN_DENIED` | 通过原工作台入口重新取得当前插件会话。 |
| `INVALID_FILTER / INVALID_FIELD_TYPE / INVALID_BOOLEAN / INVALID_LIMIT / LIMIT_OUT_OF_RANGE / INVALID_SPEED_SCHEDULE` | 检查查询值、JSON 类型、MiB/s 范围与每周限速时间窗格式。 |
| `INVALID_BATCH_SIZE / BATCH_LIMIT_EXCEEDED / INVALID_TORRENT_FILE / TORRENT_TOO_LARGE` | 检查批量数量（1–50）、单文件 2 MiB 上限与 `.torrent` bencode 结构。 |
| `INVALID_URI / INVALID_MAGNET_URI / UNSUPPORTED_DOWNLOAD_SCHEME / SSRF_INTERNAL_ADDRESS_DENIED / SSRF_INTERNAL_HOST_DENIED` | 检查链接类型、磁力标识和目标主机。 |
| `INVALID_PATH / LOCAL_PC_PATH_ON_NAS / INVALID_SUBFOLDER_NAME / DATA_POOL_NOT_READY / DATA_POOL_OWNER_UNKNOWN` | 从目录选择器重新选择机主数据目录，必要时等待池挂载、恢复属主。 |
| `TASK_NOT_FOUND / DUPLICATE_DOWNLOAD_TASK / TASK_ALREADY_COMPLETED / ENGINE_TASK_PENDING` | 刷新下载列表并使用当前任务 ID；等待元数据解析后再控制任务。 |
| `ENGINE_NOT_COMPLETED / ENGINE_MANIFEST_INVALID / PAYLOAD_NOT_ON_DISK / PAYLOAD_SIZE_MISMATCH` | 仍未满足落盘条件，展示核验结果。 |
| 429 `ENGINE_OP_BUSY` | 等待现有维护操作；有 `activeOperation` 时可用其 ID 跟踪。 |
| `INVALID_OPERATION_ID / OPERATION_NOT_FOUND` | 检查部署操作 ID；后者表示找不到保留记录。 |
| `INVALID_IMAGE_REF / INSUFFICIENT_DATA_SPACE / UNMANAGED_CONTAINER_CONFLICT / CONTAINER_NOT_MANAGED / ENGINE_NOT_INSTALLED` | 检查镜像、系统分区容量及容器归属，再选择可用的引擎动作。 |
| `NAT_CONFIRMATION_REQUIRED / BRIDGE_CIDR_UNAVAILABLE` | 核对显式确认或网桥探测结果。 |
| `ENGINE_RPC_ERROR / ENGINE_UNAVAILABLE / ENGINE_UNCONFIGURED` | 以响应中的错误和引擎状态为准，检查容器及本机控制接口。 |

HTTP 路由与持久化由[下载后端](../shared/plugin_families/downloader/backend.py)及[HTTP 服务](../shared/plugin_families/downloader/http_server.py)实现，目录、身份与请求体安全校验位于[插件运行时公共实现](../shared/plugin_runtime/security_io.py)；[下载工作台](../frontend/src/workbenches/DownloadWorkbench.tsx)在存在活动传输且页面可见时自动刷新任务列表，受管引擎部署则通过独立进度卡按任务 ID 轮询。

删除任务并清理文件时，客户端应传入弹窗显示的 `expectedCompleted` 布尔值；省略仅授权清理未完成文件。若落盘确认状态已变化，服务返回 409 `DELETE_SCOPE_CHANGED`，保持任务及文件不变，须刷新后重新确认。若引擎先于下一轮 NAS 核验完成，仍须重新确认；延后取消才得到的引擎完成结果会保留文件。仅移除任务记录不受此约束。未完成的多文件任务会保留已下完或缺少进度信息的普通文件。清理前服务会确认引擎停写；若数据池离线时无法记录文件指纹，或恢复后同一路径已换成别的文件，也会保留。后台撤销若在重试期内仍未确认停写，会保留磁盘文件，只尝试移除引擎记录；若引擎未确认移除，下载日志会单独提示。
