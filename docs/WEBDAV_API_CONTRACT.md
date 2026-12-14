# WebDAV 文件桥接插件 API

机主可以将 NAS 上的一个目录通过 HTTPS 共享给电视、手机或电脑，也可以让 NAS 在后台从 WebDAV、OpenList 和支持的网盘下载文件。市场沿用 `webdav` 这个插件 ID，已安装旧版的设备可原位更新，原有远端连接与定时任务继续使用。

## 入口与认证

下表所有路径均相对当前工作台 HTML 的 `plugin-base-path`（例如市场入口 `/plugin/<uid>/pluginhub/apps/webdav` 或局域网入口 `/apps/webdav`），凭据直接读取同页的 `session-token` 与 `csrf-token`。读请求携带 `X-Webdav-Session` 或 `xiaomi_webdav_session` Cookie，写请求还须携带 `X-CSRF-Token` 并提交 JSON 对象（经局域网进入时另需 Hub 登录会话）。

插件控制接口成功时返回 `ok: true`，业务错误通常返回 `ok: false, errorCode, error`；`GET /healthz` 仅用于探测插件服务存活。需要注意，远端 WebDAV 账号属于 NAS 主动发起的出站连接凭据，而工作台会话则用于管理 NAS 本机的配置与任务。

正式安装的 `xiaomi-webdav.service` 从 `/data/plugin/webdav/current` 启动，经 `/run/xiaomi-webdav/http.sock` 接收代理请求，回环探活端口为 `18120`；连接配置与任务状态默认存于 `/data/backup/plugins/webdav/state`，实际文件则传输至任务指定的目标目录。

## 局域网共享与远程访问

在工作台的「局域网共享」中选择机主数据区内已有的子目录，设置独立用户名、密码和端口，按需启用写入，然后启用共享。默认只读。状态变为运行中后，将页面给出的 HTTPS 地址和账号填入播放器或 WebDAV 客户端。使用自动生成的证书时，先把页面提供的根证书导入客户端的信任库。使用自有域名时可导入对应的 PEM 证书链和未加密私钥，客户端通过证书覆盖的域名连接。

「远程访问」提供两种方式。DDNS 适合家中可从公网入站的 IPv4 或 IPv6。选择 Duck DNS 或 Cloudflare 并填写域名、地址类型与令牌，使用 Cloudflare 还需填写 Zone ID 并使用 DNS only 记录。IPv4 下将路由器的外部端口映射到 NAS 的 HTTPS 共享端口，IPv6 下在防火墙放行对应端口，域名须与共享证书匹配。运营商 CGNAT 下没有可用入站地址时，可选择 frp，填入已有 frps 的地址、控制端口、令牌以及允许映射的外部端口。随包 frpc 将该端口转发到本地 HTTPS 文件服务。

页面显示的是 DNS 服务商的更新结果或 frps 接受代理的状态。用手机关闭 Wi-Fi，通过外部 HTTPS 地址登录、浏览并读取文件，可验证公网链路。停用远程访问会停止 DNS 更新或断开 frp 隧道，已有 DNS 记录和路由器端口映射需在各自管理端移除。

| 方法与路径 | 输入 | 成功响应 |
| --- | --- | --- |
| GET `/api/share` | 无 | `share` 含 `enabled, running, error, directory, sandboxRoot, username, hasPassword, readOnly, port, address, certificateMode, certificatePem, trustCertificatePem` |
| POST `/api/share/configure` | `enabled, directory, username, password?, readOnly, port, certificateMode`。证书模式为 `selfSigned` 或 `custom`，更新自有证书时一并提交 `certificatePem, privateKeyPem`。单独提交 `{"enabled":false}` 可停止共享 | `share` 为保存后的状态。使用 `running` 和 `error` 判断是否已监听；空密码沿用已有密码 |
| GET / POST `/api/remote` | GET 读取现态。POST 传 `mode`（`off / ddns / frp`）。启用时填 `publicHost, publicPort, token`。DDNS 使用 `provider, family, zoneId?`，frp 使用 `serverHost, serverPort` | `remote` 含公开配置及 `status, message, url, updatedAt, hasToken`。相同服务可留空沿用已存令牌 |

文件服务独立提供 WebDAV 协议。工作台的账号、网盘凭据和下载任务仍由 Hub 管理会话访问。首次安装和旧版升级均须由机主主动启用共享；原有 `httpsEnabled` 和 `readOnlyGuest` 设置不会开放端口。

## 设置与远端连接

| 方法与路径 | 输入 | 成功响应及含义 |
| --- | --- | --- |
| GET `/api/status` | 无 | `poolReady, settings, connections[], tasks[], nasDirectories[]`，目录为机主数据根下的逻辑路径 |
| POST `/api/settings` | `{httpsEnabled?, readOnlyGuest?}`，提供的设置值使用布尔类型 | `settings` 含 `httpsEnabled, httpsPort, readOnlyGuest, sandboxRoot`。`httpsPort` 固定为 5006。旧接口保留偏好以兼容存量客户端。实际共享配置通过 `/api/share/configure` 管理 |
| GET `/api/connections` | 无 | `connections[]`，每项含 `id, name, provider, url, username, hasPassword` |
| POST `/api/connections` | `{id?, name, provider?, url?, username?, password?, credential?}`；新增省略 `id`，修改传既有 ID。不同服务的授权字段见下文 | `connection`，字段同连接列表。API 仅公开是否已保存密码。协议、主机、端口或账号变更时，按凭据重输规则处理 |
| POST `/api/connections/delete` | `{id}` | `deletedConnectionId`。仍被任务引用时返回 409，应先处理引用该连接的任务 |

`url` 使用 `http://` 或 `https://`，凭据分别填入 `username` 和 `password`。后端校验远端地址和 DNS 结果，拒绝回环、未指定、链路本地等被禁止的目标。编辑同一站点且用户名不变时，空密码保留既有密码；跨站点且原有密码或新用户名非空时需提供密码，已有密码的连接更改用户名也需重新输入密码。保存连接只确认配置已写入。可用远端列目录验证读权限，再按任务方向验证复制结果。

在「文件传输 → 添加远程连接」选择服务。WebDAV 和 OpenList 使用服务地址与可选账号密码，OpenList 填实例的 `/dav/` 地址，挂载内容由该实例的驱动与账号决定。PikPak 使用账号密码。OneDrive、Google Drive、华为云空间使用电脑完成授权的单节 rclone 配置：在电脑运行 `rclone config`，选相应服务并完成网盘选择和授权，再将 `rclone config show 连接名称` 输出的该节粘贴到工作台。只将凭据交给自己的 NAS。保存后可浏览连接核对账号及读取权限。

`provider` 支持 `webdav`（默认）、`openlist`、`onedrive`、`drive`、`huaweidrive` 和 `pikpak`。OAuth 配置使用 `credential` 字符串传入，已保存的凭据只回显 `hasPassword`。OneDrive 配置应含 `drive_id` 和 `drive_type`。每条连接的服务类型固定，切换类型时新建连接。115 和个人阿里云盘继续使用各自的第一方插件。

## 浏览与新建目录

| 方法与路径 | 输入 | 成功响应 |
| --- | --- | --- |
| GET `/api/directories` | 查询 `target=nas`（默认），可选 `parent` | `{ok, target:"nas", directories}`；目录数组包含所选父目录自身及可见的直属子目录，省略 `parent` 时从机主数据根列起 |
| GET `/api/directories` | 查询 `target=remote&connectionId=…`，可选 `parent`，默认 `/` | `{ok, target:"remote", directories}`；返回所选连接下的子目录路径，如 `/photos`。工作台更换连接后重新选择远端目录 |
| GET `/api/entries` | 查询 `connectionId`，可选 `parent`（默认 `/`） | `entries[]` 含 `name, path, isDir, size`，可选择单个文件或整个目录 |
| POST `/api/directories/mkdir` | `{target?:"nas", parentPath?, name}`，省略父路径使用机主数据根 | `{ok, target:"nas", path, directories}`，含更新后的父目录列表 |
| POST `/api/directories/mkdir` | `{target:"remote", connectionId, parentPath?, name}`，省略父路径使用 `/` | `{ok, target:"remote", path}`。如需更新列表，再查询对应远端父目录 |

NAS 路径位于 `/nas/pool0/<owner>/data` 下。远端路径以 `/` 为根，相对于所选连接 URL，不包含 NAS 目录前缀。`name` 是单个子目录名，新建 NAS 与远端子目录及下载任务新建的 NAS 目录段均校验跨平台命名规范（禁止 `/ \`、控制及不可见字符、`< > : " | ? *`、以 `.` 开头的隐藏目录、首尾空白与尾随点号、Windows 保留设备名，以及超过 120 字符或 UTF-8 超过 255 字节的名称）；若 NAS 同级目录已存在仅大小写不同的项目，返回 409 `SUBFOLDER_CASE_CONFLICT`。远端目录枚举实际执行 `rclone lsjson --dirs-only`，新建执行 `rclone mkdir`。

## 创建、执行与观察任务

| 方法与路径 | 输入 | 成功响应 |
| --- | --- | --- |
| GET `/api/tasks` | 无 | `tasks[]`，包含当前任务配置、状态与最近一次执行信息 |
| POST `/api/tasks` | `{name, direction?, connectionId, nasPath, remotePath, remoteKind?, schedule?}` | `task`。初始状态为 `queued`。方向为 `upload`（默认）或 `download`；周期为 `manual / 15m / 1h / 6h / 24h`，默认 `6h` |
| POST `/api/tasks/action` | `{taskId, action:"run_now"}` | HTTP 202，`{ok, accepted:true, task}`。任务已进入后台，通过 GET `/api/tasks` 或 GET `/api/status` 观察结果 |
| POST `/api/tasks/action` | `{taskId, action:"delete"}` | HTTP 200，`{ok, deletedTaskId}`。运行中暂不允许删除任务；删除配置不删除已复制的文件 |

在「文件传输 → 新建传输任务」选择下载方向和网盘连接，在「浏览文件」里点选文件或整个目录，再选择 NAS 保存目录。「立即下载到 NAS」创建手动任务并启动，页面显示执行结果。`remoteKind` 默认 `directory`；单文件下载传 `file`，使用 `rclone copyto` 以原文件名写入 NAS 目标目录。原生网盘连接支持下载，WebDAV 和 OpenList 也支持上传。

目录上传以现有 NAS 目录为源、远端目录为目标。下载以远端目录为源、NAS 目录为目标，创建任务时可在机主数据目录内创建缺少的目标子目录。执行使用 `rclone copy --links=false`；该动作复制新增或发生变化的文件，并保留目标端独有文件。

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
