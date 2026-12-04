# WebDAV 文件桥接插件 API

WebDAV 工作台用于管理远端 WebDAV 连接，以及 NAS 机主目录与远端目录之间的单向复制任务。后端在执行阶段调用随包自带的 `rclone` 完成远端目录列举、新建目录与双向可选传输，浏览器前端只需直接请求插件 JSON API。

## 入口与认证

下表所有路径均相对当前工作台 HTML 的 `plugin-base-path`（例如市场入口 `/plugin/<uid>/pluginhub/apps/webdav` 或局域网入口 `/apps/webdav`），凭据直接读取同页的 `session-token` 与 `csrf-token`。读请求携带 `X-Webdav-Session` 或 `xiaomi_webdav_session` Cookie，写请求还须携带 `X-CSRF-Token` 并提交 JSON 对象（经局域网进入时另需 Hub 登录会话）。

插件控制接口成功时返回 `ok: true`，业务错误通常返回 `ok: false, errorCode, error`；`GET /healthz` 仅用于探测插件服务存活。需要注意，远端 WebDAV 账号属于 NAS 主动发起的出站连接凭据，而工作台会话则用于管理 NAS 本机的配置与任务。

正式安装的 `xiaomi-webdav.service` 从 `/data/plugin/webdav/current` 启动，经 `/run/xiaomi-webdav/http.sock` 接收代理请求，回环探活端口为 `18120`；连接配置与任务状态默认存于 `/data/backup/plugins/webdav/state`，实际文件则传输至任务指定的目标目录。

## 设置与远端连接

| 方法与路径 | 输入 | 成功响应及含义 |
| --- | --- | --- |
| GET `/api/status` | 无 | `poolReady, settings, connections[], tasks[], nasDirectories[]`，目录为机主数据根下的逻辑路径 |
| POST `/api/settings` | `{httpsEnabled?, readOnlyGuest?}`，提供的设置值使用布尔类型 | `settings` 含 `httpsEnabled, httpsPort, readOnlyGuest, sandboxRoot`。`httpsPort` 固定为 5006。本地 HTTPS 共享、只读来宾两个开关只保存偏好。出站复制结果由任务状态给出 |
| GET `/api/connections` | 无 | `connections[]`，每项含 `id, name, url, username, hasPassword` |
| POST `/api/connections` | `{id?, name, url, username?, password?}`；新增省略 `id`，更新传既有连接 ID 和完整名称、URL、用户名 | `connection`，字段同连接列表。API 仅公开是否已保存密码。协议、主机、端口或账号变更时，按凭据重输规则处理 |
| POST `/api/connections/delete` | `{id}` | `deletedConnectionId`。仍被任务引用时返回 409，应先处理引用该连接的任务 |

`url` 使用 `http://` 或 `https://`，凭据分别填入 `username` 和 `password`。后端校验远端地址和 DNS 结果，拒绝回环、未指定、链路本地等被禁止的目标。编辑同一站点且用户名不变时，空密码保留既有密码；跨站点且原有密码或新用户名非空时需提供密码，已有密码的连接更改用户名也需重新输入密码。保存连接只确认配置已写入。可用远端列目录验证读权限，再按任务方向验证复制结果。

## 浏览与新建目录

| 方法与路径 | 输入 | 成功响应 |
| --- | --- | --- |
| GET `/api/directories` | 查询 `target=nas`（默认），可选 `parent` | `{ok, target:"nas", directories}`；目录数组包含所选父目录自身及可见的直属子目录，省略 `parent` 时从机主数据根列起 |
| GET `/api/directories` | 查询 `target=remote&connectionId=…`，可选 `parent`，默认 `/` | `{ok, target:"remote", directories}`；返回所选连接下的子目录路径，如 `/photos`。工作台更换连接后重新选择远端目录 |
| POST `/api/directories/mkdir` | `{target?:"nas", parentPath?, name}`，省略父路径使用机主数据根 | `{ok, target:"nas", path, directories}`，含更新后的父目录列表 |
| POST `/api/directories/mkdir` | `{target:"remote", connectionId, parentPath?, name}`，省略父路径使用 `/` | `{ok, target:"remote", path}`。如需更新列表，再查询对应远端父目录 |

NAS 路径位于 `/nas/pool0/<owner>/data` 下。远端路径以 `/` 为根，相对于所选连接 URL，不包含 NAS 目录前缀。`name` 是单个子目录名。远端目录枚举实际执行 `rclone lsjson --dirs-only`，新建执行 `rclone mkdir`。

## 创建、执行与观察任务

| 方法与路径 | 输入 | 成功响应 |
| --- | --- | --- |
| GET `/api/tasks` | 无 | `tasks[]`，包含当前任务配置、状态与最近一次执行信息 |
| POST `/api/tasks` | `{name, direction?, connectionId, nasPath, remotePath, schedule?}` | `task`。初始状态为 `queued`。方向为 `upload`（默认）或 `download`；周期为 `manual / 15m / 1h / 6h / 24h`，默认 `6h` |
| POST `/api/tasks/action` | `{taskId, action:"run_now"}` | HTTP 202，`{ok, accepted:true, task}`。任务已进入后台，通过 GET `/api/tasks` 或 GET `/api/status` 观察结果 |
| POST `/api/tasks/action` | `{taskId, action:"delete"}` | HTTP 200，`{ok, deletedTaskId}`。运行中暂不允许删除任务；删除配置不删除已复制的文件 |

上传以现有 NAS 目录为源、远端目录为目标。下载以远端目录为源、NAS 目录为目标，创建任务时可在机主数据目录内创建缺少的目标子目录。执行使用 `rclone copy --links=false`；该动作复制新增或发生变化的文件，并保留目标端独有文件。

`task` 中的 `id, name, direction, connectionId, nasPath, remotePath, schedule, nextRunAt` 描述任务和下次调度；`nextRunAt` 为 Unix 秒，手动任务为 null。`status` 可为 `queued / running / completed / failed`，结合 `lastRunText, serverConfirmedCompleted` 判断业务结果。服务重启时，先前正在运行的任务回到 `queued`，`serverConfirmedCompleted` 重置为 false。任务还返回以下执行目标。

- `nextTarget` 是当前连接配置解析出的下次执行目标，含连接标识、名称、URL、用户名、方向和两端路径。
- `activeRunTarget` 只在运行中公开，描述本次启动时选定的目标。连接编辑后，当前执行与下一次执行可能使用不同端点。
- `lastExecution` 保存最近执行结果，尚无结果时为 null。旧目标上的成功不能证明新目标已复制；工作台显示路线还可读取 `routeSummaryText`。

## 错误与验证

| HTTP 及错误码 | 客户端处理 |
| --- | --- |
| 400 `INVALID_WEBDAV_URL / INVALID_WEBDAV_SCHEME / URL_EMBEDDED_CREDENTIALS_DENIED / CREDENTIALS_REENTRY_REQUIRED` | 检查端点、账号字段及是否需要重输密码 |
| 400 `INVALID_TARGET / INVALID_REMOTE_PATH / INVALID_SUBFOLDER_NAME / INVALID_DIRECTION / INVALID_SCHEDULE / INVALID_ACTION` | 使用对应端点的字段、路径和枚举值 |
| 401/403 会话、CSRF 或 `SSRF_ADDRESS_DENIED / SSRF_LOOPBACK_DENIED / REMOTE_PATH_TRAVERSAL_DENIED` | 检查工作台会话、远端地址或路径 |
| 404 `CONNECTION_NOT_FOUND / TASK_NOT_FOUND`；409 `CONNECTION_IN_USE / TASK_ALREADY_RUNNING / CONNECTION_CHANGED` | 刷新连接和任务快照，核对任务引用与当前执行后再操作 |
| 502 `REMOTE_WEBDAV_ERROR / REMOTE_MKDIR_FAILED` | 核查远端服务是否在线、账号权限、父路径与 TLS；异步复制失败从任务状态和最近执行结果读取 |

接口行为与后端实现见 [WebDAV 后端](../hub/services/webdav_service.py)，随包传输程序与校验摘要见[适配器清单](../adapters/webdav/spec.json)；工作台任务及 ARM64 `rclone` 的实测范围见[验收基线](VALIDATION.md#rp05-实机覆盖与边界)。
