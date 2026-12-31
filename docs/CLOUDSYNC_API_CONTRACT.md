# 云盘同步工作台共用 API

[115 网盘](115SYNC_API_CONTRACT.md)与[阿里云盘](ALIYUNDRIVESYNC_API_CONTRACT.md)共用同一套工作台路由，两款插件彼此独立保存各自的 App ID、云账号绑定与任务记录。下表所有路径均相对当前打开的插件工作台前缀（以页面注入的 `plugin-base-path` 为准）：局域网从 Hub `/apps/<插件 ID>` 进入，小米市场从 `/plugin/<uid>/pluginhub/apps/<插件 ID>` 进入，固定快捷入口则从 `/plugin/<uid>/xmhub<插件 ID>` 进入。

## 请求与响应

所有业务 `GET` 均须携带对应插件会话，写请求还须同时携带页面提供的 `X-CSRF-Token`（两款插件的会话头和 Cookie 名见各自入口说明）。需要参数的 `POST` 请求提交 JSON 对象，二维码启动、轮询和健康检查均接受零长度请求体或 `{}`。下列成功响应均为 HTTP 200 并包含 `ok: true`，其中“状态快照”指下文描述的完整 `GET /api/status` 返回体。

| 方法与路径 | 查询参数或 JSON 字段 | 成功响应 |
| --- | --- | --- |
| GET `/api/status` | 无 | 状态快照 |
| POST `/api/appid/verify` | `{appId}` | 状态快照。供应商验证成功后保存 App ID，并签发首张二维码 |
| POST `/api/auth/qr/start` | `{}` | 状态快照，内含新二维码 |
| POST `/api/auth/qr/poll` | `{}` | 状态快照及 `pollStatus`，取值 `pending / authorized / expired / stale` |
| POST `/api/auth/health-check` | `{}` | 状态快照。已有账号时向供应商核对连接，按需刷新授权，结果见 `phase, exceptionType` |
| GET `/api/auth/reconcile` | 无 | `reconciliationStatus, cleanupIncomplete, phase, sessionEpoch, activeAccount`，用于退出超时后核实本机保存的绑定状态 |
| POST `/api/auth/logout` 或 `/api/auth/unbind` | 账号校验字段，另可传 `wipeLocalData?, actionType?` | 状态快照。清理后退出成功还返回 `completedPaths` |
| GET `/api/directories` | 可选 `parent`，省略时从本用户数据根目录开始 | `directories: string[]`，包含当前目录及可选择的直接子目录，均为 NAS 逻辑路径。目录或数据池不可访问时可返回空列表 |
| POST `/api/directories/mkdir` | `{parentPath?, name}`，省略父路径时使用本用户数据根目录 | `path, directories`，分别是新目录路径与刷新后的同级目录列表 |
| GET `/api/tasks` | 无 | `tasks: Task[]`，当前绑定账号的任务。未绑定时为空数组；连接异常但绑定仍有效时可继续返回已保存的任务 |
| POST `/api/tasks` | 账号校验字段，加 `name, nasPath, cloudPath, direction?, schedule?` | `task`，新建任务初始为 `queued` |
| POST `/api/tasks/action` | 账号校验字段，加 `taskId, action` | `pause / resume / run_now` 返回 `task`；`delete` 返回 `deletedTaskId` |

**账号校验字段**为当前 `activeAccount.accountId` 对应的 `expectedAccountId` 及 `sessionEpoch` 对应的 `expectedSessionEpoch`（正整数）。新建/操作任务和退出/解绑均必填。账号切换或重新授权后，旧页面应刷新状态、核对账号，再让用户决定是否继续。

**目录命名约束**：`POST /api/directories/mkdir` 以及下载任务在 NAS 侧自动创建的新目录段，均按 Linux 与 Windows/SMB 双端兼容规则校验，拒绝路径分隔符、控制及不可见字符、`< > : " | ? *`、以 `.` 开头的隐藏目录、首尾空白与尾随点号、Windows 保留设备名以及超过 120 字符或 UTF-8 超过 255 字节的名称，同级存在仅大小写不同的项目时返回 409 `SUBFOLDER_CASE_CONFLICT`；磁盘上已存在的存量目录及任务执行过程中按云端目录结构落盘的镜像子目录不受阻断。

**探活**使用公共处理器的 `GET /healthz`，返回 `{ok:true, service:"xiaomi-<插件 ID>"}`。正式服务的回环探活端口也把 `GET /api/status` 映射到同一健康摘要。工作台应通过已认证的业务入口取得完整状态快照。

## 状态与账号

| 字段 | 客户端含义 |
| --- | --- |
| `providerId, poolReady, savedAppId, sessionEpoch` | 插件 ID、NAS 数据池可用性、已保存的公开应用标识、当前云账号会话代次 |
| `phase, exceptionType` | `phase` 为 `unconfigured / qr_connecting / connected / exception`。异常原因可为 `app_id_invalid / auth_expired / network_unreachable`，正常时为 `null` |
| `qrCodeToken, qrUrl, qrExpired` | 当前扫码会话标识、用于展示二维码的内容、是否过期。没有待扫码会话时前两项为空串；轮询由后端选择当前二维码，客户端提交空对象即可 |
| `activeAccount` | 未绑定时为 `null`，绑定后含 `accountId, accountName, quotaUsedText, quotaTotalText, completedPaths`。容量是供应商提供的展示文本 |
| `tasks` | 当前账号的任务列表；每项含 `id, accountId, name, direction, nasPath, cloudPath, schedule, percent, status, serverConfirmedCompleted, lastRunText, checkpointOffsetBytes`。偏移量单位为字节 |
| `reconciliationStatus, cleanupIncomplete, tokenPersistPending` | 本机绑定状态为 `confirmed_connected / confirmed_logged_out`；后两项分别表示清理仍待完成、最新授权状态待写入。连接异常时仍可能保有账号绑定 |

App ID 长度须为 4–64 个 ASCII 字符（首字符为字母或数字，其余可用字母、数字、点、下划线与连字符）。提交新的有效 App ID 时，若当前已绑定账号，后端会先暂停现有任务并保存断点，再切换至新账号扫码态；扫码过期后重新调用 `qr/start` 即可，若轮询返回 `stale` 表示旧扫码会话已过时，页面应以快照中的最新状态为准。授权成功后列表只展示当前绑定账号的任务；用户切换其他账号时原账号任务按账号隔离保留，日后重新扫码原账号即可找回。

普通退出默认 `wipeLocalData=false`，仅暂停任务、保存断点并清除当前云端授权，完整保留任务配置与已完成文件；若显式传入 `wipeLocalData=true`，则会一并清理该账号的任务、断点、缓存及受管临时文件（两端已经同步完成的文件始终保留，`completedPaths[]` 会返回去重后的 `{side, path}` 目录摘要，其中 `side` 为 `NAS` 或 `CLOUD`）。上述两个退出接口只操作云盘授权，不会影响 Hub 登录或工作台插件会话。

若退出时的清理步骤未完全成功，接口会返回 HTTP 409（含 `ok: false, logoutFailure: "cleanup_incomplete", error, completedPaths, remainingArtifactCount, sessionEpoch, activeAccountId`）。此时前端应保留原账号展示并先核实状态，选择继续清理时需带上当前账号校验字段和 `actionType: "continue_cleanup"`（该动作与 `wipeLocalData: false` 互斥；普通退出可省略 `actionType` 或传 `"logout"`）。

## 任务与文件

- `name` 去除首尾空白后为 1–120 字符，排除控制字符。`direction` 为 `upload`（默认，从 NAS 到云盘）或 `download`（从云盘到 NAS）。`nasPath` 使用目录选择接口返回的用户数据路径，上传源必须已存在，下载目标可由后端创建。`cloudPath` 为以 `/` 开头的云端目录；支持根目录和含空格的名称，拒绝 `.`、`..`、反斜线、控制字符和全空白目录段。
- `schedule` 支持 `manual / 15m / 1h / 6h / 24h`，缺省 `6h`。周期任务按设定间隔触发首次运行，手动任务用 `run_now` 开始。新建返回只表示任务已保存。NAS 后台执行文件传输，工作台可通过 `GET /api/tasks` 或状态快照刷新进度。
- 状态为 `queued / transferring / confirming / completed / paused`。`percent=100` 且 `serverConfirmedCompleted=false` 表示仍待确认；后端完成传输与校验后才设置 `completed` 和 `serverConfirmedCompleted=true`。失败原因、暂停或重启后的说明见 `lastRunText`。上传和下载会使用断点，已完成文件按清单核对；下载临时文件验证后才替换本地目标文件。
- 再次上传时，只有本地内容未变且云端目标目录中的文件名、大小和 SHA-1 均与上传记录相符，才会跳过该文件。零字节文件允许云端省略 SHA-1，若提供则必须匹配。有远端文件 ID 时只复核该 ID，旧记录缺少 ID 时才按名称查找。阿里云盘按上传时分配的实际名称复核，旧记录未保存名称时按本地文件名复核。
- `pause` 保存断点并停止该任务的周期触发，`resume` 恢复未完成任务，`run_now` 可立即再次执行已完成任务。`delete` 删除该任务及其受管临时状态，已完成的业务文件保留。重启后传输中和确认中的任务恢复为 `paused`，保留断点；因重启暂停的周期任务可在到期时重新调度。

## 升级与回退

请先将 Hub 升至 `1.3.4` 或更高版本，再从市场分别更新 115 云备份和阿里云盘备份。两款插件从 `0.1.14` 起声明 `minDataVersion=1`、`dataVersion=2`，允许保留旧任务和断点升级。新版能读取单文件账本和分片账本，恢复时会在快照上按顺序回放 `__ledger_journal__`。安装期间服务可响应健康检查，等 Hub 释放部署锁且安装记录已标明本插件支持增量日志后，才启动调度和传输。如果更新失败且候选服务未能停止，安装记录仍指向旧格式时，它不会接手任务；请先修复安装。

旧版只读取账本头和分片。日志压实后，旧版能读到该时点的完整快照。还有未压实的增量时，即使断点字节数相同，旧版也可能重复上传或下载。暂停任务并不保证日志已经压实。Hub 按插件声明的[数据格式版本](DEPLOYMENT.md#手动安装第三方插件)判断兼容性，不根据分片头的 `version: 2` 或日志是否存在放行降级。保留数据卸载后仍会拦截不兼容的旧包。

需要保留进度时，请勿强制降级、删除日志或清理配置。若已换回旧版且尚未运行任务，请先装回支持日志的版本再恢复。若旧版已续传，中断后保存的断点可能回退，再升级时残留日志还可能覆盖旧版新写的完成记录。请先暂停任务、保留状态并核对两端文件，再决定如何恢复。

## 常见失败

| HTTP 与标识 | 调用方处理 |
| --- | --- |
| 400 `UNEXPECTED_FIELDS / INVALID_FIELD_TYPE / INVALID_BOOLEAN` | 按路由修正字段，布尔值使用 JSON 布尔类型 |
| 400 `MISSING_EXPECTED_ACCOUNT / MISSING_EXPECTED_SESSION_EPOCH` | 从当前状态快照取得账号与代次 |
| 400 `invalid_app_id / APP_ID_UNCONFIGURED / NO_PENDING_QR_SESSION` | 核对供应商 App ID，按当前扫码状态重新发起授权 |
| 400 `INVALID_TASK_NAME / INVALID_DIRECTION / INVALID_SCHEDULE / INVALID_CLOUD_PATH / INVALID_TASK_ACTION` | 修正任务参数 |
| 401 `UNAUTHORIZED`，403 `INVALID_CSRF_TOKEN / CROSS_ORIGIN_DENIED / IDENTITY_FORBIDDEN` | 从有效工作台入口恢复插件会话 |
| 404 `TASK_NOT_FOUND` | 重新读取当前账号的任务列表 |
| 409 `ACCOUNT_NOT_CONNECTED / ACCOUNT_CHANGED / ACCOUNT_SESSION_CHANGED` | 重新获取账号快照，防止对旧账号执行操作 |
| 409 `TASK_ALREADY_COMPLETED / TASK_IO_BUSY / CLEANUP_INCOMPLETE_LOCKED / pause_failed` | 已完成任务可重新运行；I/O 尚未停止或清理未完成时，按状态完成当前操作再重试 |
| 503 `network_error / TOKEN_PERSIST_FAILED / DATA_POOL_NOT_READY` | 分别检查供应商连接、授权状态写入和 NAS 数据池，再刷新状态 |

常规错误统一返回 `{ok:false, errorCode, error}`，清理未完成则采用上文独立结构；另外健康检查在云端连通异常时也可能返回 HTTP 200 及 `phase: "exception"`，调用方应以业务字段为准（所有返回报文均绝不包含供应商访问令牌或刷新令牌）。

路由与后台服务由 [`CloudSyncRequestHandler` 与 `CloudSyncBackend`](../hub/services/cloudsync_service.py) 实现，[云盘后端测试](../tests/test_cloudsync_backend.py)已通过本地服务与模拟供应商覆盖扫码、双账号隔离、退出清理、分片上传及断点下载；RP05 实机覆盖范围与真实账号待验边界见[验收基线](VALIDATION.md#rp05-实机覆盖与边界)。
