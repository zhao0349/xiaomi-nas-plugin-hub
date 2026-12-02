# 云盘同步工作台共用 API

[115 网盘](115SYNC_API_CONTRACT.md) 和 [阿里云盘](ALIYUNDRIVESYNC_API_CONTRACT.md) 使用同一套路由，每个插件独立保存自己的 App ID、云账号和任务。下表的路径相对于所打开的插件工作台。以页面注入的 `plugin-base-path` 为准，LAN 从 Hub 的 `/apps/<插件 ID>` 进入，小米市场从 `/plugin/<uid>/pluginhub/apps/<插件 ID>` 进入，固定到客户端的插件从 `/plugin/<uid>/xmhub<插件 ID>` 进入。

## 请求与响应

业务 GET 需要对应插件的会话，POST 还需要页面提供的 `X-CSRF-Token`。两个插件各自的会话头和 Cookie 见其入口文档。带参数的 POST 提交 JSON 对象，使用表中列出的字段；二维码启动、轮询和健康检查也接受空请求体。下列成功响应均为 HTTP 200，包含 `ok: true`。表中的“状态快照”指下节列出的完整 `GET /api/status` 响应。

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

App ID 为 4–64 个 ASCII 字符，首位须为字母或数字，其余可用字母、数字、点、下划线和连字符。提交有效 App ID 时若有活动账号，后端先暂停任务、保存断点，再切换至扫码状态。扫码过期后重新调用 `qr/start`；收到 `stale` 表示原扫码结果已过时，按快照中的当前状态展示。授权成功后仅展示返回账号的任务。用户更换账号时原任务按账号保留，之后重新授权同一账号可取回。

普通退出默认 `wipeLocalData=false`，会暂停任务、保存断点、清除当前云授权并保留任务配置与已完成文件。`wipeLocalData=true` 还清理该账号的任务、断点、缓存和受管临时文件。已完成的 NAS 和云端文件保留，`completedPaths[]` 返回去重的 `{side, path}` 目录摘要，`side` 为 `NAS` 或 `CLOUD`。两个退出入口都操作当前云账号，Hub 登录与插件工作台会话另行管理。

清理未完成时返回 HTTP 409，字段为 `ok:false, logoutFailure:"cleanup_incomplete", error, completedPaths, remainingArtifactCount, sessionEpoch, activeAccountId`。客户端应保留账号展示并重新核对状态；继续清理时传当前账号校验字段和 `actionType:"continue_cleanup"`。该操作与显式 `wipeLocalData:false` 冲突。普通退出可省略 `actionType` 或用 `"logout"`。

## 任务与文件

- `name` 去除首尾空白后为 1–120 字符，排除控制字符。`direction` 为 `upload`（默认，从 NAS 到云盘）或 `download`（从云盘到 NAS）。`nasPath` 使用目录选择接口返回的用户数据路径，上传源必须已存在，下载目标可由后端创建。`cloudPath` 为以 `/` 开头的云端目录；支持根目录和含空格的名称，拒绝 `.`、`..`、反斜线、控制字符和全空白目录段。
- `schedule` 支持 `manual / 15m / 1h / 6h / 24h`，缺省 `6h`。周期任务按设定间隔触发首次运行，手动任务用 `run_now` 开始。新建返回只表示任务已保存。NAS 后台执行文件传输，工作台可通过 `GET /api/tasks` 或状态快照刷新进度。
- 状态为 `queued / transferring / confirming / completed / paused`。`percent=100` 且 `serverConfirmedCompleted=false` 表示仍待确认；后端完成传输与校验后才设置 `completed` 和 `serverConfirmedCompleted=true`。失败原因、暂停或重启后的说明见 `lastRunText`。上传和下载会使用断点，已完成文件按清单核对；下载临时文件验证后才替换本地目标文件。
- `pause` 保存断点并停止该任务的周期触发，`resume` 恢复未完成任务，`run_now` 可立即再次执行已完成任务。`delete` 删除该任务及其受管临时状态，已完成的业务文件保留。重启后传输中和确认中的任务恢复为 `paused`，保留断点；因重启暂停的周期任务可在到期时重新调度。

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

错误通常返回 `{ok:false, errorCode, error}`；清理未完成使用上述独立响应。健康检查可能返回 HTTP 200 和 `phase:"exception"`，需要读取业务状态。返回报文不包含供应商访问令牌或刷新令牌。

路由与响应由 [CloudSyncRequestHandler 和 CloudSyncBackend](../hub/services/cloudsync_service.py) 实现。仓库中的[云盘后端测试](../tests/test_cloudsync_backend.py)使用本地服务及模拟供应商覆盖扫码、双账号隔离、退出清理、分片上传和断点下载；当前 RP05 验收记录覆盖状态展示与非法 App ID 拦截，真实云账号的授权与传输仍待验收。[验证范围](VALIDATION.md)
