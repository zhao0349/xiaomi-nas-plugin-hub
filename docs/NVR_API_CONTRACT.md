# 摄像头录像插件 API

本插件仅管理机主手动添加的 RTSP 摄像机，小米原厂 `ipc` 应用仍负责管理米家摄像机；工作台与已安装服务的实机验证边界见文末。

## 入口与认证

插件前端从工作台 HTML 的 `plugin-base-path`、`session-token` 和 `csrf-token` 三个 `<meta>` 读取公开前缀与会话凭据，下表控制路径均拼接在当前公开前缀之后：市场入口为 `/plugin/<uid>/pluginhub/apps/nvr`，已固定入口为 `/plugin/<uid>/xmhubnvr`，局域网入口则为当前 Hub 前缀下的 `/apps/nvr`（固件可能传入带或不带 `u` 前缀的用户编号）。由于 Windows `micro-app` 顶层窗口可能运行在 `file:` 协议下，前端须使用客户端提供的 HTTP(S) 基址构造公开路径。

- 控制请求使用 `X-Nvr-Session` 或 `xiaomi_nvr_session` Cookie；所有 `POST` 请求均发送 JSON 对象并附带 `X-CSRF-Token`（无业务参数时传 `{}`），经由局域网访问时还需具备有效的 Hub 登录会话。
- 成功 JSON 响应包含 `"ok": true`，业务错误通常返回 `{"ok":false,"errorCode":"…","error":"…"}`；列表为空、探测失败或能力字段缺失各有独立语义，前端应按接口返回值如实提示。
- 播放媒体前须先以 `credentials: "include"` 调用 `POST /api/media/session` 获取由浏览器托管的 HttpOnly Cookie 授权；后续 HLS 播放器的 XHR 需设置 `withCredentials = true`，原生 `<video>` 与 WebSocket 则直接使用当前 HTTP(S) 入口对应的媒体地址（HTTPS 对应 `wss:`），由浏览器按地址自动附带 Cookie。播放期间须在 `expiresAt` 到期前续签；若收到 `403`，可从当前工作台尝试重新签发一次，仍未授权则停止播放。

## 状态和控制

下表“结果”列列出成功响应中与 `ok` 同级的字段。

| 方法与路径 | 请求 | 结果 |
| --- | --- | --- |
| GET `/healthz` | 无，免插件会话 | `{"ok":true,"service":"xiaomi-nvr"}`。检查插件服务是否应答；引擎和摄像机状态见 `/api/state` |
| GET `/api/state` | 无 | `engine, storage, cameras, capabilities, deviceTimeZone, legacyShm` |
| GET `/api/storage/dirs` | 可选查询 `parent`，首次省略 | `directories: string[]`，供 FolderBrowserModal 浏览 |
| POST `/api/storage/dirs` | `{parent, name}` | `path, directories`，分别为新目录的逻辑路径和刷新后的父目录列表。`name` 按 Linux 与 Windows/SMB 双端兼容规则校验（拒绝 `/ \`、控制及不可见字符、`< > : " | ? *`、以 `.` 开头的隐藏目录、首尾空白与尾随点号、Windows 保留设备名，以及超过 120 字符或 UTF-8 超过 255 字节的名称）；同级存在仅大小写不同的项目时返回 409 `SUBFOLDER_CASE_CONFLICT` |
| GET `/api/storage/time-zones` | 无 | `timeZones: string[]`，包含当前配置的时区。当前选中值从 `/api/state` 的 `deviceTimeZone` 读取 |
| POST `/api/storage/config` | 必填 `recordingDir, retentionDays, diskThresholdPercent`。可选 `segmentSeconds, deviceTimeZone` | `storage`。原片目标时长为 30 至 600 整秒，时区选自上面的列表。省略任一可选字段会保留其已有值 |
| POST `/api/storage/legacy-shm/clear` | `{}` | `cleared, legacyShm`。仅清理与当前受管录像库 inode/device 精确匹配的旧版 `/dev/shm/sqlite-shm-*` 常规残留文件 |
| POST `/api/engine/action` | `{action}`，取 `start`、`stop` 或 `restart` | `engine`，之后重新查询状态观察进程和摄像机 |
| POST `/api/cameras/discover` | 可选 `mode`（`lan / range / auto`，默认 `lan`）、`ipRange`（RFC1918 私有 IPv4 地址、范围或 CIDR，单次最多 254 台主机）、`ports`（最多 8 个端口）、`timeoutSec`（`0.3–5` 秒） | `mode, scannedHosts, devices[]`。每项含 `id, ip, port, xaddr, name, manufacturer, model, hardware, source, alreadyAdded, existingCameraId, existingCameraName`；已匹配存量摄像机主机时标记 `alreadyAdded: true` |
| POST `/api/cameras/onvif-resolve` | `{xaddr, username?, password?}`，仅允许局域网 RFC1918 私有 IPv4 的 ONVIF HTTP/HTTPS 服务地址 | `device`（含 `ip, port, xaddr, manufacturer, model, firmwareVersion, serialNumber, suggestedName`）、`mainUrl, subUrl, profiles[]`。支持 WS-Security `UsernameToken` 摘要认证与 HTTP Digest 回退；返回的 RTSP 地址均剥离内嵌凭据并通过同源主机安全校验 |
| POST `/api/cameras/probe` | 主流及可选子流字段，可选 `cameraId` 复用已保存的源 | `probed`，每路有独立结果 |
| POST `/api/cameras/save` | 新增提供 `name, mainUrl`。编辑提供 `id`。可选源字段及 `enabled, recordingEnabled, audioEnabled, keepMainPassword, keepSubPassword` | `camera` |
| POST `/api/cameras/toggle` | `{id, recordingEnabled?, audioEnabled?}`，至少一个布尔开关 | `camera` |
| POST `/api/cameras/recording-mode` | `{cameraId, recordingMode, motionSensitivity}`。模式为 `continuous` 或 `motion`，灵敏度为 `low / medium / high` | `camera`。两项设置一起保存；切换模式时传入当前灵敏度即可保留该值 |
| POST `/api/cameras/recording-rules/save` | `{cameraId, id?, name, weekdays, start, end}` | `camera`。省略 `id` 新建，提供已有规则 ID 时修改该摄像机的规则 |
| POST `/api/cameras/recording-rules/delete` | `{cameraId, id}` | `camera`，包含删除后的 `recordingRules` |
| POST `/api/cameras/reprobe` | `{id}` | `camera`，含更新后的 `probed` |
| POST `/api/cameras/delete` | `{id, confirmDelete:true}` | `id`。移除配置并停录，磁盘上的原片保留。该相机的媒体入口随即失效 |
| POST `/api/media/session` | `{}` | `expiresAt, ttlSec, mediaBasePath` 及响应头 `Set-Cookie` |
| POST `/api/auth/logout` | `{}` | `ok`，同时撤销该插件会话派生的媒体授权 |

在「存储与引擎」保存设置后，运行中的引擎会立即重新加载配置，已停止的引擎则会在下次启动时应用新设置。由于原片按关键帧切段封口，实际片长可能略偏离目标时长；修改插件时区后，新归档的日期目录与文件名以及回看日历、筛选和导出展示均采用新时区，历史原片则继续保留原有的路径与文件名。

摄像机卡片中的「录像规则」列出了当前设备的 `recordingRules`。规则名称去除首尾空白后须为 1–32 个字符（允许字母、数字、普通空格、连字符与下划线）；每条规则至少勾选一天星期几（`weekdays` 中 `1` 代表周一、`7` 代表周日），`start` 与 `end` 均采用 `HH:MM` 格式，左闭右开且只有终点支持 `24:00`。若需跨午夜录像，按开始日与次日拆成两条规则即可（例如每日夜间录像可设为 `23:00–24:00` 与 `00:00–06:00`）。

引擎会按配置时区匹配星期与时间段：当录像总开关开启时，无规则代表全天允许录像，配置了规则则命中任一条即进入允许时段；总开关关闭时仍可正常编辑规则与模式。若删除最后一条规则，面板会提前提示该摄像机的录像模式将恢复为全天生效，确认后才执行删除，磁盘上的已有原片始终保留。

每台摄像机默认处于持续录像模式，运动灵敏度默认为中；在录像模式菜单中选中灵敏度档位会同时切换为画面变动录像（手机端需点击确定才应用设置，收起菜单后展示已保存档位）。启用画面变动录像并在允许时段内时，引擎会持续监听画面：一旦触发，即写入此前已缓冲的约 10 秒原始音视频（音轨遵循该相机的音频开关），并在画面持续变动期间保持录制，直到最后一次变动后延录 30 秒。刚开启监听、流断线重连或刚进入允许时段时，可预录的历史内容从该时刻起算；状态字段中，`motionListening` 表示正在监听变动，`recording` 表示正在写入原片。

变动检测直接复用主码流，将可独立解码的关键帧缩放到 160 × 120 灰度图后先做曝光与局部亮度变化补偿：当画面发生大范围变亮、变暗或偏色时，引擎会从相隔较远的区域估计全局灰度位移，借此抑制光线突变及走时不变的时钟底板带来的误触，同时仍在同一帧内检查包括四角在内的局部运动目标。

低档需要较大区域出现明显变化才会触发；高档则会进一步识别小目标在旧位置消失、新位置出现的成对亮暗变化（两处位置都须具备局部对比度），因此零散传感器噪点或时钟数字的细笔画较难误触发录像。

监听期间，引擎会依据近期灰度图分区域估计各处的背景噪声：相邻帧已可确认的明显运动会立即触发，较弱的变化则会继续比较一段短窗口内物体两侧边缘的移动趋势，从而在稳定区域识别更细微的动作、在噪点较多区域提高抗干扰门槛（三档灵敏度仍完全由机主决定，且自适应学习状态仅存于当前监听会话的内存中；开发机上可使用[运动检测评测工具](../scripts/nvr-motion-eval/README.md)将生产判定与 ViBe 算法横向对照）。

取样间隔方面，高档最短为 450 毫秒，中、低档为 900 毫秒，实际节奏仍受限于摄像机自身的关键帧间隔。若目标仅在两次采样之间短暂经过或在缩略图上过小，仍存在漏录可能；此外，原片必须从可独立解码的关键帧起步，在高码率或多路同时开启导致预录缓冲写满时，实际写入的预录长度也可能短于 10 秒。

离线评测可通过解码实际写出的 MP4 并与标注区间对齐，核对录像覆盖率及亮度阶跃防误触表现；长 GOP 场景可能因关键帧间隔影响单次直接触发，但预录仍可覆盖动作区间。现场长期误报率及漏录率仍需按实际摄像机录像标注统计。[录像覆盖率测量方法](../scripts/nvr-motion-eval/README.md#实际录像覆盖率)

受管引擎在原片封口后仅保留轻量的 MP4 结构与时长抽检，不会在每次录制事件结束时再对整段录像发起一次额外解码。

- **源与凭据**：主流字段为 `mainUrl, mainUsername?, mainPassword?`，子流为 `subUrl?, subUsername?, subPassword?`（支持 `rtsp://` 与 `rtsps://` 及 RFC1918 内网摄像机，明确拦截回环、未指定和链路本地地址）。编辑摄像机时若省略未修改的 URL 或传 `keepMainPassword` / `keepSubPassword`，可沿用已存凭据；清空 `subUrl` 即可移除子流（前端仅展示脱敏后的 URL）。每次更改摄像机分辨率、音频编码或子流配置后，建议执行一次重测。

- **状态字段**：

| 对象 | 字段与单位 |
| --- | --- |
| `engine` | `status` 为 `stopped / starting / running / failed`；含 `pid`、`uptimeSec`、`version`、`rssBytes`、`cpuPercent`、`lastError`、`poolReady`、`storageConfigured`、`recordingCount`、`activeCameraCount`。CPU 以单核为 `100%`；进程未运行或尚无采样时指标可为 `null`。 |
| `storage` | `recordingDir, poolRoot, poolReady, poolTotalBytes, poolFreeBytes, recordingsBytes, retentionDays, diskThresholdPercent, diskThresholdNotice, deviceTimeZone, segmentSeconds, archiveLayoutAvailable, updatedAt`。路径为机主数据池逻辑路径，容量单位为字节；容量与计数缓存 `30` 秒，不可读时可为 `null`。 |
| `cameras[]` | `id, name, enabled, recordingEnabled, recordingMode, motionSensitivity, recordingRules, online, recording, motionListening, mainUrlMasked, subUrlMasked, hasMainCredentials, hasSubCredentials, audioEnabled, probed, archiveChannel, archiveDirectory, archiveLayoutAvailable`。档案通道编号保持稳定，重命名摄像头不会丢失既有历史目录映射。 |
| `probed` | `probedAt, main, sub, error`。每路 `StreamProbe` 含 `available, videoCodec, width, height, fps, audioCodec, audioSampleRate, audioChannels, error`（采样率单位为 `Hz`，无音轨或尚无测量值时字段可为 `null`）。 |
| `capabilities` | `hasFfmpeg, ffmpegVersion, mediaBasePath, downloadBridge, officialIpcNotice`。下载桥由共享辅助模块 [`shared/plugin_runtime/download_bridge.py`](../shared/plugin_runtime/download_bridge.py) 按当前网关入口下发 `androidNormalDownload, windowsMicroApp, browserHttp` 三个布尔标志：独立局域网入口（`lan`）仅开启 `browserHttp`，官方客户端入口（`market` / `projection`）仅开启原生下载桥接并禁用 `browserHttp`，前端再结合 [`nasDownload.ts`](../frontend/src/lib/nasDownload.ts) 宿主环境探测结果统一派发下载。 |
| `legacyShm` | `count, files`（每项为 `{name, sizeBytes}`）。报告当前已登记与活动录像库在 `/dev/shm` 下精确匹配的旧版 `sqlite-shm-<ino>-<dev>` 常规残留文件；工作台仅在 `count > 0` 时展示顶部一键清理提示条，清理后自动隐藏。 |

- **录像库**：首次配置时须选择机主 `data/` 下的专用空目录（已登记的原有录像库可再次选回）。录像默认保留 `30` 天，数据池占用上限默认 `85%`，分别支持设为 `1–3650` 天和 `50–99` 的整数；保存前页面会显示服务端返回的 `diskThresholdNotice`。录像超过保留天数，或数据池占用达到设定阈值时，引擎都会清理专用录像库内的录像；达到占用阈值时，仍在保留期内的录像也可能被清理。切换录像库后，时间轴与媒体下载授权均同步切换至当前库；未选定目录或数据池未挂载时无法启动引擎。

## 时间轴与下载

| 方法与路径 | 查询或 JSON | 结果 |
| --- | --- | --- |
| GET `/api/recordings/days` | `cameraId, month=YYYY-MM` | `cameraId,month,days,deviceToday,deviceTimeZone,deviceUtcOffsetMinutes` |
| GET `/api/recordings/bounds` | `cameraId` | `cameraId,firstStart,lastEnd` 及设备日历信息。没有已索引录像时两个边界均为 null |
| GET `/api/recordings/coverage` | `cameraId,date` 或 `cameraId,from,to`，最多 31 天 | `cameraId,from,to,coverage` 及设备日历信息。每个着色区间含 `startTime,endTime`；绘图时合并不足一秒的间隙 |
| GET `/api/recordings/locate` | `cameraId,at`，旧原生入口使用 `from` | 返回覆盖该时刻或其后首份录像的 `segment`，到末尾时为 null |
| GET `/api/recordings/list` | 必填 `cameraId,date`。可选 `page`（默认 1）、`pageSize`（默认 20，可取 20、50 或 100）、`hour,minute`。指定分钟须同时指定小时 | `cameraId,date,from,to,segments,total,totalPages,page,pageSize` 及设备日历信息。按原片开始时间筛选 NAS 当地日期、小时和分钟，再按开始时间和 ID 排序 |
| POST `/api/recordings/delete-request` | `{cameraId,recordingId}` | `confirmationId,expiresAt,recordingId,displayName`。确认限当前会话，有效期 120 秒，`expiresAt` 为 Unix 秒。同一会话再次申请会替换上次确认 |
| POST `/api/recordings/delete-confirm` | `{confirmationId}` | 一次确认后返回 `{recordingId,deleted:true}`。插件从列表、时间轴和媒体入口排除该文件，并保留原文件 |
| POST `/api/recordings/bulk-delete/count` | `{cameraId,date,hour?,minute?}` | 只返回匹配的 `count`。日期为 NAS 当地的一个自然日，小时和分钟为整数，指定分钟时必须指定小时 |
| POST `/api/recordings/bulk-delete/init` | 同上 | 重新统计并固定本次确认的记录集合。返回 `count,challenge`。零条时 `challenge` 为 null，否则包含 `challengeId,nonce,issuedAtMs,expiresAtMs,ttlSec,minDelaySec` |
| POST `/api/recordings/bulk-delete/confirm` | `{challengeId,nonce,issuedAtMs,confirmed:true}` | 同一工作台会话登记已勾选知情确认，返回 `confirmed:true` |
| POST `/api/recordings/bulk-delete/submit` | `{challengeId,nonce,issuedAtMs}` | 确认已登记且距 `init` 签发已满 3 秒后可提交。服务端在同一事务内重新核对记录集合并解除追踪，返回实际处理的 `count`。集合变化时须重新确认 |
| POST `/api/recordings/bulk-delete/cancel` | `{challengeId,nonce,issuedAtMs}` | 关闭二级确认时作废凭证，返回 `cancelled:true`。确认有效期为 5 分钟，一次提交只生效一次 |
| GET `/api/recordings/missing-cleanup/status` | 无 | 获取后台清理任务 `job` 和待确认通知 `notice`。读取保留通知 |
| POST `/api/recordings/missing-cleanup/start` | `{confirmed:true}` | 启动全库检查并立即返回 `job,notice`。已有任务运行时返回该任务，保留已有通知 |
| POST `/api/recordings/missing-cleanup/dismiss` | `{jobId}` | 手动清除与编号匹配的通知或已结束任务，返回当前 `job,notice` |
| GET `/api/recordings/timeline` | `cameraId, date=YYYY-MM-DD` 或 `cameraId, from, to`；可选 `limit`（默认 100，最多 200）、`cursor` | `cameraId,from,to,segments,coverage,gaps,totalRecordings,nextCursor,hasMore` 及设备日历信息。当前工作台前端已改用 `/api/recordings/{bounds,days,coverage,locate,list}`，本接口为兼容直接 API 调用方保留 |
| POST `/api/recordings/prepare-download` | `{recordingId,mode:"original"}` 或 `{recordingId,mode:"compat_aac"}` | `{ok,fileServicePath,filename,size,mtime,mimeType,browserDownloadUrl}` |
| POST `/api/recordings/prepare-playback` | `{cameraId,from,to,continuous?}`，RFC3339，最多 10 分钟 | 准备任务，见下文 |
| POST `/api/recordings/prepare-export` | `{cameraId,from,to}`，同上 | 准备独立 MP4；不改写原片 |
| GET `/api/recordings/preparations/<jobId>` | 无 | 当前任务状态及可用结果。订阅编号不存在或已过期时返回 HTTP 404（`NVR_PREPARATION_MISSING`） |
| POST `/api/recordings/cancel-preparation` | `{jobId}` | 释放本次调用的订阅，返回 `jobId,state:"cancelled"`。其他观看者仍可继续 |
| POST `/api/snapshots/prepare-download` | 原始 PNG 图像请求体（`Content-Type: image/png`，大小须在 `24 B`–`8 MiB` 之间），可选查询参数 `filename` | `{ok,fileServicePath,filename,size,mtime,mimeType,browserDownloadUrl}`，暂存至 `/nas/pool0/<owner>/data/PluginHub-Exports/nvr-snapshots/` |

`date` 和 `month` 均按配置的 NAS 时区解析，前端以服务返回的真实日期范围为准；显式 `from`、`to` 需使用带时区的 RFC3339 字符串，并通过 `URLSearchParams` 正确编码 `+` 号。返回区间左闭右开，会包含跨过起点的已封口片段；单次时间轴查询上限为 48 小时，其中概览覆盖完整范围，明细按起点及 ID 分页（下一页保持同一相机与范围，回传 `nextCursor` 作为 `cursor` 或别名 `seq`；旧工作台常用 `seq` 配默认页长 100 通过既有 Hub 原生入口翻页，新版入口同时也透传 `limit` 和 `cursor`）。

每个 `segments[]` 包含 `id, cameraId, startTime, endTime, durationSec, fileSize, videoCodec, audioCodec, audioKnown, audioSampleRate, audioChannels, finalized, displayName, playUrl, aacHlsUrl, downloadUrl`。日历与列表只读数据库索引，不逐片检查磁盘文件或解析音轨，其中 `audioKnown: false` 及 `null` 代表音频未知，不能等同于无声；若从文件管理器手动移走原片，列表会暂留旧记录，可由机主运行失效记录清理解除追踪（实际播放或下载时仍会严格核对库根、相机目录、文件身份、符号链接与大小）。时间字段均为 RFC3339，长度单位分别为秒和字节，媒体 URL 相对**工作台根目录**解析（例如 `media/recordings/<id>/file?download=0`）。

单片下载仅接受必填字段 `recordingId` 与 `mode`：`original` 直接取回原片，`compat_aac` 支持不超过 10 分钟的片段（单段因关键帧延迟封口时允许额外最多 10 秒，较长范围使用时间范围导出）并把转码生成的 MP4 保存在录像库的 `NVR-Exports/` 下。返回的 `fileServicePath` 以 `/pool0/data/` 开头、`mtime` 为 Unix 整秒：Android 小米智能存储 `1.0.10.531` 不会向社区插件页面预置全局 `hs_callHandler`，因此工作台需经同源顶层或当前窗口的 `flutter_inappwebview`（`callHandler` 或底层 `_callHandler`）与 `android_webview` 调用 `hs_webCallAppHandler` 提交 `normal_download` 及 `pathList`，并在桥接所在的顶层窗口注册与现有分发器链式共存的 `hs_appCallBackToWeb`（同时兼容直接暴露 `hs_callHandler` 或 `WebViewJavascriptBridge` 的环境）；在手机客户端 WebView 中若未检测到原生桥接，前端会直接报错并阻止回退为 `<a download>`（避免跳出至失效的 `127.0.0.1:<port>` 外部浏览器页面）。Windows `micro-app` 则跨越当前窗口、`proxyWindow`、`rawWindow` 及同源祖先窗口查找 `microApp.dispatch` 与宿主基址，全流程通过客户端当前通道的 `assetBase` 向 `/cgi-bin/luci/filemgr/get_pool_info` 发送已认证 JSON `POST`（请求体为 `{}`），用返回的 `data.webDAV.alias_root` 拼接同一逻辑路径并派发 `params.cmd = "download"`，由宿主流式写盘；由于 Electron 顶层 `file://` 下的原生 `<a download>` 下载导航不会携带 `Partitioned` 的 `xiaomi_nvr_media_session` Cookie，请求会被网关以 `403` JSON 拒收并被下载框识别为无法保存的 `file.json`，因此 Windows 桌面客户端（以及所有官方客户端入口 `entry != "lan"`）同样隐藏「直链下载 MP4」并阻止回退为浏览器下载或拉起外部局域网浏览器，仅在经 `X-Xiaomi-LAN-Proxy-Token` 认证的独立局域网面板会话中允许使用 `browserDownloadUrl`（服务重启后如需浏览器兼容下载，须重新调用准备接口）。

上述单原片接口保持兼容不变，而多段范围导出使用独立的 `prepare-export`。前端派发下载的结果状态仅取 `called / acknowledged / failed`（与准备任务状态无关）：其中 Android 等待 1.2 秒无回调时记为 `called`（仅代表已调起客户端，不会自动重提），收到合法对象或 JSON 字符串且 `code` 为 `0`（或无非零 `code`）时记为 `acknowledged`（只证明桥接方已应答，尚不能替代原生任务创建或落盘校验）；浏览器与 Windows 下载器调用也统一置为 `called`——页面提示、桥接回调与磁盘实际文件必须分开观察。此外，已封口原片会直接复制，不会为生成友好名称再做冗余副本。

### 有限范围准备

准备响应返回 `jobId,state,requestedRange`（状态取值为 `queued`、`running`、`ready`、`failed` 或 `cancelled`，后三者为互斥终态；失败时附带 `error:{code,message}`）。只有进入 `ready` 后才会发布可用媒体资源，同时返回 `actualRange,entries,gaps,overlaps,durationSeconds`：每条 `entry` 含 `recordingId,startTime,endTime,mediaStartSec,mediaEndSec`，`gaps` 和 `overlaps` 均使用 `{startTime,endTime}` 数组（由于依赖关键帧起播，实际选区可能略微外扩；录像缺口不填充假画面，时间重叠也保留原始片段，且原片 ID 仅作界面高亮与操作定位，不因此逐片重建播放器）。

时间轴回看时可传 `continuous: true`：若同一时间窗口跨越纯视频与音视频边界，当前清单会在交界处截止，`entries`、`actualRange` 与缺口统计均只涵盖已交付片段，同时通过可选字段 `resumeFrom` 指示下一段播放器的起点；若原片末片播完且索引结束晚于实际媒体画面，续播位置也会自动跳过空白并以下一段开头为上限。普通范围播放省略 `continuous` 时会一次准备整个请求范围，范围导出则始终完整处理整段选区。

播放结果另外提供静态 HLS VOD 清单地址 `mediaUrl`；导出结果则附带与单原片结构一致的 `download` 对象（导出前会实际校验各段编码、轨道与初始化参数，不会强行拼接不兼容编码）。需注意请求范围、实际范围、缺口、重叠与可播放总时长各自独立（`durationSeconds` 不等同于墙钟跨度）；前端导出页展示实际范围、空档与至少 1 秒的重叠提示，而不单独渲染 `durationSeconds`。

历史回放须在引擎运行时进入，首次加载保持暂停。播放器整个会话复用同一个常驻 `<video>` 元素（在用户点击播放时同步解锁移动端有声播放权限，并如实同步缓冲、重连与被动暂停状态），后台仅按当前进度与倍速提前向服务端准备下一段对齐原片边界的 HLS 范围，并在切换过去后释放旧订阅；拖动时间轴时中心线固定，松手停顿 2 秒后按 NAS 时区定位（落入空档时自动吸附至下一段开头），点按时间轴也可直接预选（跨午夜时日期栏同步切换），等待定位期间可点「取消」或按 `Esc` 撤销、按 `Enter` 立即触发；触屏双指捏合只调整比例尺，单指松开后仍可继续拖动。无论手动定位、跨日还是自动连播，均保留当前的播放/暂停、倍速与静音状态。日期栏展示最近 30 个自然日并仅允许点选有录像的日期（选定后定位至当日首段，「最近一段」则直达末段开头）；时间轴可跨午夜连续拖动，范围覆盖这 30 个自然日内首段起播至末段结束，更早期的录像可在「录像管理」中按日期查找回放。

实时监控、历史回放与原片回放均提供抓拍功能（暂停态同样可用）：局域网浏览器端直接从画布生成 PNG 触发本地下载而不写入存储池；在小米手机与桌面客户端内则先将画布 PNG 经 `POST /api/snapshots/prepare-download` 原子落盘至 `/nas/pool0/<owner>/data/PluginHub-Exports/nvr-snapshots/`（保留最近 10 份并自动清理超过 7 天的旧文件），再经通用下载通道唤起客户端原生传输队列保存。三个视图共用同一套自研播放器控制栏：非全屏时采用紧贴视频下沿的暗色一体底栏（原片回放不再依赖原生 `<video controls>`，而是在控制按钮上方提供通栏进度条，并将「下载当前原片」放在播放器下方的原片信息行中），全屏时统一切换为画面底部半透明自动隐藏控制层。各视图与全屏态保持完全一致的键位顺序：左下角固定为播放/暂停按钮，其右侧依次展示直播状态（延迟超过 8 秒时附带「回到最新」按钮）、历史回放当前时刻或原片 `当前 / 总时长`；右下角从右向左依次固定为全屏/退出全屏、静音/开启声音（实时监控无音轨时占位禁用以保持按钮不移位）、倍速菜单（历史回放与原片回放均支持鼠标悬浮或点击展开 `0.5× / 1× / 2× / 4×` 菜单）以及抓拍按钮。实时监控的「画质与码流」「开声播放模式」和「视频流传输协议」设置栏默认直接展开在播放器下方，其中「画质与码流」提供「智能省流」「主码流」和「子码流」三项选择；选择「主码流」或「子码流」后仅在当前客户端通过 `localStorage`（`xiaomi_nas_nvr_live_quality`）记住并在下次打开时自动应用，切回「智能省流」即恢复默认的移动端流畅开播、电脑端/局域网高清开播策略（遇到未配置子码流的摄像机时自动使用主码流且不覆盖客户端偏好）。非全屏状态下点击视频画面任意位置均可切换暂停或播放，并支持键盘 `Space`/`Enter`（原片回放另支持左右方向键快退/快进 5 秒）；全屏状态下，电脑端鼠标移入画面即可呼出控制栏且点击画面直接暂停/继续，触屏端轻点画面则切换控制栏与中央播放/暂停按钮的显示（播放中 3 秒无操作自动隐藏，暂停、悬停控制栏、展开倍速菜单或拖动进度条时保持常驻），退出全屏时继续保留原有的播放态与进度。三类视图共用同一套手机端全屏旋转策略：优先请求原生全屏并尝试 `screen.orientation.lock('landscape')`（在标准浏览器等可自动横屏环境中直接采用原生横屏，不做二次旋转）；若原生全屏静默失败则自动回退到顶层窗口全屏，且当触屏设备全屏后视口仍保持竖向时，先读取重力传感器区分左横（`+90°`）与右横（`-90°`），传感器不可用或无法判定横屏倾角时默认兜底顺时针旋转 `90°`。

「录像管理」独立提供单段原片的播放、下载、范围导出与记录删除：桌面端日期筛选既支持键盘直输也可下拉展开该月全部有效日期（可选天数随年月变化），窄屏与手机端（含横屏）则弹出滚轮选择器；导出卡片与列表支持原地切选同一 NAS 日期（切走列表日期不会打断在途导出），关闭小时筛选时会联动清除分钟筛选并按整天查询；单原片读取与列表查询在引擎停止时依然可用。每行删除均需当场确认，确认后即标记排除（重扫时继续忽略，原始文件留待机主经文件管理器处置）。

批量删除采用两级确认且始终限定当前摄像机：第一级按所选日期、小时与分钟统计匹配条数（不受分页限制），点击「删除」进入第二级确认卡核对 NAS 当地日期、时段及数量，勾选确认并等倒计时结束才可提交，且与单条删除一样只解除索引追踪、绝不删除磁盘原片。

回放与导出共用同一个后台准备线程，最多允许 4 个排队任务，相同源身份与时间范围共享结果（取消仅释放当前调用方的引用）。当准备队列空闲时，`prepare-playback` 与 `prepare-export` 会在首次请求短等至多 0.25 秒，命中缓存或快速完成时直接返回 `ready`；常规时长（8–90 秒）的需转码音频原片按整片转码并缓存为通用 AAC VOD 分片，再按请求窗口从中裁剪片段清单，避免跨窗口重复转码。任务出队时若已等待超过 30 秒即标记失败；进入 `running` 后另计 180 秒的处理时限，单个 FFmpeg 子进程超过 120 秒也会超时失败。单次范围最多包含 256 份原片，单次准备预算为 128 MiB，总缓存上限 512 MiB（超额时提示缩小范围）。命中缓存时不再等待 FFmpeg 长锁，活动资源按租约保护并在无引用后可回收；任务静置 20 分钟后过期，服务重启后也须重新发起准备。

### 全库失效记录清理

「批量删除与清理」第一级中的「删除失效记录」是独立的全库操作。机主确认按钮旁的警告后，服务在后台分批检查所有已登记录像库中已结束、仍受追踪的 H.264/H.265 记录，覆盖所有摄像机和日期。每个索引以开始扫描时的最高行号为上限，新追加的行留待下次检查。检查按索引目录和文件名判断是否存在，同名文件的内容、大小和可播放性不属于判定条件。服务在写入索引前再次核对缺失的文件名，仅归档仍缺失的记录。归档后即使把同名原片放回原处，恢复扫描也会保留该记录的排除标记。

三个接口都返回 `job,notice`。两者可以分别为 `null`。

- `job` 包含 `id,status,scanned,removed`。`scanned` 是本次已检查的索引条目数，`removed` 是本次已成功解除追踪的条目数。任务状态为 `running`、`completed` 或 `failed`。失败时还有可展示的 `error`。存储不可用或服务中断时，已提交批次仍然有效，工作台显示失败原因。
- 每次完整完成检查都会更新持久化的 `notice:{id,removed,runs}`，包括清除零条的情况。`id` 对应最近一次完成的任务，`removed` 和 `runs` 累计上次手动清除提示以来已完整完成的任务。新任务运行或失败时，以前的成功通知仍可见。切换标签、刷新页面和重新登录均保留提示。
- 工作台顶部以警示黄色显示完成数量。机主点「清除提示」时传当前 `notice.id`，单独关闭失败提示时传失败任务的 `job.id`。旧编号不会清除更新的通知。

### 原片档案

带 `humanArchive` 能力标记的受管引擎直接写入 `01-门口/2026-12-01/14时/` 等真实目录；完成文件名包含日期、实际起止时间、通道/名称和UTC偏移。同名追加可读序号，不覆盖旧文件。摄像头改名只改变后续归档，历史路径按映射访问；旧的 cameraId 日期桶仍可读取和恢复。内部ID保留在程序索引，普通用户无需读数据库寻找原片。

工作台「存储与引擎」可设置 30 至 600 整秒的原片目标时长，默认 30 秒。引擎在可用关键帧切段，实际片长可能偏离目标。完整 MP4 封口后才能回看，调长目标时长也可能延后最新录像出现在历史回看中的时间。

## 流式媒体

### 存储池原片的读取边界

录像索引保存录制结束时的文件长度，回放前不计算整段录像的 SHA-256。原片播放、原片下载准备、回看和范围导出都检查普通文件、索引长度与 MP4 视频描述。头部检查按偏移跳过媒体数据，每个文件最多读取 64 KiB 结构字段、遍历 2048 个结构块。复用结果时按设备、inode、长度、修改和状态变更时间识别文件；更换文件后重新检查。该检查用于限制读取成本，无法鉴定画面真伪，也无法发现所有媒体内容损坏。

读取历史录像的 FFmpeg 与 FFprobe 运行在独立低优先级进程中。Linux 上每个进程最多使用一个 CPU 核，CPU 时间上限为 60 秒，虚拟地址空间上限为 384 MiB，单个输出文件上限为 128 MiB。输入强制按本地 MOV/MP4 解析，限制可探测字节、分析时长和流数量。超出限制或无法解析时，该次播放准备或导出返回失败，可继续选择其他录像。

下表的路径相对 `mediaBasePath`（已含结尾斜线）。媒体清单中的 URI 相对**该清单**解析。媒体请求通过短期 Cookie，或由 LAN 网关逐次验证的已登录会话授权。后端复核机主、当前安装、入口和摄像机或录像归属，投影还要保持固定。

| 方法和相对路径 | 参数与响应 |
| --- | --- |
| GET/HEAD `live/<cameraId>/hls/index.m3u8`，以及同目录清单、分片 | `quality=main\|sub&audio=none\|aac`，默认 `main,none`。经典 HLS。非网页原生音频可选 AAC 直播。子流须已配置 |
| GET `live/<cameraId>/flv` | `quality=main\|sub`，HTTP-FLV 持续输出。引擎返回的 `X-Stream-Quality` 可用于显示实际质量 |
| GET `live/<cameraId>/ws` | WebSocket Upgrade，`quality=main\|sub&audio_only=0\|1`。保留上游帧协议，含 `0x05` 音频配置及 `0x03` 音频数据。实际协商画质见上游首个协商消息 |
| GET/HEAD `recordings/<recordingId>/file` | `download=0\|1`，准备接口可另返回 `mode=compat_aac`。支持单一 HTTP bytes Range、206、416、Content-Range、Content-Length、Accept-Ranges 和下载文件名 |
| GET/HEAD `vod/<cameraId>/playlist.m3u8` | `recordingId` 选择单段，或以 `from, to` 查询时间范围内的相交片段。`audio=auto\|aac\|none` 按实际录像音轨选择兼容处理 |
| GET/HEAD `vod/<cameraId>/<recordingId>/<asset>` | 从清单获取初始化文件和分片 URL。资产请求再次检查片段与相机的对应关系 |
| GET/HEAD `prepared/<jobId>/index.m3u8` 及清单资产 | 已准备好的有限范围，所有资源均使用相同受管媒体授权；不能将尚未完成的任务状态当媒体返回 |
| GET/HEAD `prepared/<jobId>/export.mp4` | 已发布的独立导出文件，支持原有 Range 下载；原片正常保留期清理不使已完成导出失效 |

媒体 Cookie 名为 `xiaomi_nvr_media_session`，含 `HttpOnly; Secure; SameSite=None; Partitioned`，Path 限于当前媒体前缀。默认 600 秒，服务端验证签名、签发时间、有效期上限 900 秒、会话撤销与投影状态。市场退出、插件退出、取消固定或卸载后，旧授权在对应入口失效。LAN 每次媒体请求仍经过 Hub 登录检查。

## 错误处理

| 典型状态或错误码 | 前端处理 |
| --- | --- |
| 400 `INVALID_INPUT / INVALID_REQUEST / NVR_INVALID_QUERY / NVR_INVALID_RANGE / ONVIF_RANGE_TOO_LARGE` | 指出字段、日期、IP 段超限（最多 254 台主机）或时间区间错误。所有写操作只发送本契约列出的字段 |
| 401 `UNAUTHORIZED / ONVIF_AUTH_FAILED`；403 `INVALID_CSRF_TOKEN / CROSS_ORIGIN_DENIED / IDENTITY_FORBIDDEN` | 会话失效时从有效工作台入口重新取得插件会话；ONVIF 认证失败时提示核对摄像机用户名与密码并保留当前发现列表 |
| 403 `MEDIA_FORBIDDEN / NVR_MEDIA_FORBIDDEN / RTSP_HOST_DENIED` | 媒体授权或源地址/扫描网段不可用（拦截回环、链路本地、公网、组播及广播目标）。HTTP 媒体、HEAD 与 WebSocket 握手还可能仅返回 HTTP 状态 |
| 404 `CAMERA_NOT_FOUND / NVR_RECORDINGS_EMPTY / NVR_EXPORT_MISSING / NOT_FOUND` | 刷新相机、时间轴或已准备的下载 |
| 409 `STORAGE_NOT_CONFIGURED / LIBRARY_NOT_EMPTY / DATA_POOL_OWNER_UNKNOWN`；503 `DATA_POOL_NOT_READY` | 展示存储状态及服务错误，待机主选择目录或数据池恢复 |
| 409 `STREAM_UNAVAILABLE / NVR_CACHE_LIMIT / NVR_MEDIA_BUSY / NVR_EXPORT_CONFLICT` | 检查源、音轨开关、缓存空间或活动播放，请求可重新发起 |
| 409 `CAMERA_CHANGED`；503 `ENGINE_STOPPING` | 探测期间配置已变化，刷新后重试；服务正在退出时等待重新启动 |
| `ENGINE_MISSING / ENGINE_START_FAILED / ENGINE_STATE_UNAVAILABLE / ENGINE_UNAVAILABLE / ENGINE_API_FAILED` | 显示现场错误及 `engine.lastError`，重新查询引擎状态 |
| `NVR_INDEX_UNAVAILABLE / NVR_PLAYLIST_UNAVAILABLE / NVR_PLAYLIST_LIMIT / NVR_LIVE_UNAVAILABLE` | 刷新时间轴、重试当前播放或缩小 VOD 查询窗口 |
| `FFMPEG_UNAVAILABLE / FFMPEG_FAILED / FFMPEG_TIMEOUT` | 提示兼容处理失败，可选择下载原片 |

## 运行与验收边界

- 程序位于 `/data/plugin/nvr/current`。状态、私有凭据、受管配置和 SQLite 索引位于 `/data/backup/plugins/nvr/state`。systemd 在服务自己的挂载命名空间中提供可遍历的状态目录入口。引擎以机主 UID、主 GID 和附属组运行，umask 为 0007；Python 控制面所有录像索引读写也经由同一随包 `mibee-nvr hub-sql` 子命令以相同机主身份通过挂载状态目录执行，使用同一内嵌 SQLite 驱动与同目录 `-shm` 文件，在可执行引擎存在时禁止回退系统 `libsqlite3`（空闲约 30 秒自动退出以控制常驻内存）。程序卸载和配置清理均保留数据池录像及导出的文件。
- 网关监听专用 Unix socket；`127.0.0.1:18124` 仅用于探活，引擎内部 API 使用 `127.0.0.1:18125`（`v0.15.0` 另自带独立的 `127.0.0.1:6060` pprof 端口，网关不对外映射）。受管引擎基于固定上游源码与仓内补丁构建，能力标记随二进制一同打包（不带标记的旧版二进制不会被识别为支持新档案布局）；服务设定 `GOMEMLIMIT` 为 `384 MiB`，内存硬上限为 `640M`。
- `/usr/bin/ffprobe` 探测各路实际能力。兼容输出通过 `/usr/bin/ffmpeg` 复制视频并处理音频。VOD 缓存位于池内 `.xiaomi-plugin-hub-staging/<owner>/nvr-cache`，容量上限 512 MiB，按最近访问回收。AAC 直播最多并行两路，空闲 30 秒后回收。

### 已测设备与客户端条件

| 环境 | 已观察到的行为与适用条件 |
| --- | --- |
| RP05 固件 1.0.10.499，`fuse.cfs` 存储池 | ARM64 引擎支持单路 HEVC/PCMA 录制、断流恢复与正常退出封口解码。以机主身份并保留附属组时，在受测录像目录内重命名成功，原厂文件管理器与 SMB 均可访问原片，并支持复制视频并将 PCMA 音轨转码为 AAC 输出。 |
| Android 官方 App 1.0.10.531 | 蜂窝网络下带音频合成视频可播放、定位并出声；局域网平板经宿主下载队列写出的大文件与源文件哈希一致。 |
| 实体手机，机主实测 | 可选择历史录像时间并回放，蜂窝网络下载的文件可保存到手机；切换 Wi-Fi 与蜂窝网络后可恢复播放，跨过媒体会话到期时间后可续签并播放未缓冲录像。 |
| Windows 官方客户端 1.0.9.503 | 使用同一微应用内的 HTTP(S) 宿主基址、显式签发媒体 Cookie 与携带凭据的请求，播放器可正常读取媒体；宿主队列下载的大文件与源文件哈希一致，当次回 NAS 的网络路由未判定。 |

### 媒体处理开销与观测边界

- 首次兼容 HLS 回放（复制视频并转码音频）与兼容 MP4 导出均按需启动独立 FFmpeg 进程；命中 VOD 缓存的回放直接复用已有分片，不再启动 FFmpeg。
- 在 RP05 `fuse.cfs` 数据池上，进程级块设备 I/O 计数可能持续显示 `0 B`，无法将底层物理盘 I/O 单独归因到具体回放或导出操作。

### 按改动复测

- **原片归档与权限**　用独立测试目录录制并封口，在 NAS 文件管理器按摄像机、日期、小时找到可解码原片，核对文件时间与插件索引。修改切段或归档逻辑时，覆盖非整分启动、重连及跨日，检查新旧片段之间的间隔和最新录像可回看的延迟。
- **连续回放与定位**　在引擎运行时从正式入口播放带音轨的录像，至少跨两个原片边界，检查实际声画、时间定位及下一段预取。播放中与暂停时分别拖动时间轴，停手两秒后核对目标位置、倍速、声音和播放状态。并发准备或导出的改动还应检查过期任务的释放及此时正在生成的录像是否有缺口。
- **蜂窝媒体与下载**　通过关闭 Wi-Fi 且未连家庭 VPN 的官方手机客户端验证蜂窝入口。续签测试要跨过媒体会话的 `expiresAt` 并播放尚未缓冲的片段。原片下载和跨片段导出分别核对宿主任务、实际文件与离线解码，原片另可与 NAS 源文件比对 SHA-256。
