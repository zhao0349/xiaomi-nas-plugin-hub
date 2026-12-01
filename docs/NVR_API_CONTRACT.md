# 摄像头录像插件 API

插件仅管理机主添加的 RTSP 摄像机。原厂 `ipc` 应用继续管理米家摄像机。工作台和已安装服务的验证范围见文末。

## 入口与认证

从工作台 HTML 的 `plugin-base-path`、`session-token`、`csrf-token` 三个 meta 读取公开前缀及插件会话。下表中的控制路径均接在当前公开前缀后。市场入口为 `/plugin/<uid>/pluginhub/apps/nvr`，已固定投影为 `/plugin/<uid>/xmhubnvr`，LAN 入口为当前 Hub 前缀下的 `/apps/nvr`。固件可提供带或不带 `u` 的用户编号。Windows micro-app 需使用客户端提供的 HTTP(S) 基址解析公开路径，顶层窗口可能使用 `file:`。

- 控制请求携带 `X-Nvr-Session` 或 `xiaomi_nvr_session` Cookie。所有 POST 使用 JSON 对象和 `X-CSRF-Token`。无业务参数时发送 `{}`。LAN 还需当前 Hub 登录会话。
- 成功 JSON 包含 `"ok": true`。控制错误包含 `{"ok":false,"errorCode":"…","error":"…"}`。列表为空、探测失败或能力指标缺失各有独立含义，应显示接口给出的状态。
- 播放前调用 `POST /api/media/session`。使用 `credentials: "include"` 获取授权和读取媒体。浏览器管理 HttpOnly Cookie，原生 video、HLS 播放器及 WebSocket 均使用当前 HTTP(S) 入口的媒体地址。HTTPS 对应 `wss:`。在 `expiresAt` 前续签，遇到 403 可以从当前工作台重新申请一次，未获授权则停止播放。

## 状态和控制

下表“结果”列列出成功响应中与 `ok` 同级的字段。

| 方法与路径 | 请求 | 结果 |
| --- | --- | --- |
| GET `/api/state` | 无 | `engine, storage, cameras, capabilities, deviceTimeZone` |
| GET `/api/storage/dirs` | 可选查询 `parent`，首次省略 | `directories: string[]`，供 FolderBrowserModal 浏览 |
| POST `/api/storage/dirs` | `{parent, name}` | `path, directories`，分别为新目录的逻辑路径和刷新后的父目录列表 |
| POST `/api/storage/config` | `{recordingDir, retentionDays, diskThresholdPercent}` | `storage` |
| POST `/api/engine/action` | `{action}`，取 `start`、`stop` 或 `restart` | `engine`，之后重新查询状态观察进程和摄像机 |
| POST `/api/cameras/probe` | 主流及可选子流字段，可选 `cameraId` 复用已保存的源 | `probed`，每路有独立结果 |
| POST `/api/cameras/save` | 新增提供 `name, mainUrl`。编辑提供 `id`。可选源字段及 `enabled, recordingEnabled, audioEnabled, keepMainPassword, keepSubPassword` | `camera` |
| POST `/api/cameras/toggle` | `{id, recordingEnabled?, audioEnabled?}`，至少一个布尔开关 | `camera` |
| POST `/api/cameras/reprobe` | `{id}` | `camera`，含更新后的 `probed` |
| POST `/api/cameras/delete` | `{id, confirmDelete:true}` | `id`。移除配置并停录，磁盘上的原片保留。该相机的媒体入口随即失效 |
| POST `/api/media/session` | `{}` | `expiresAt, ttlSec, mediaBasePath` 及响应头 `Set-Cookie` |
| POST `/api/auth/logout` | `{}` | `ok`，同时撤销该插件会话派生的媒体授权 |

**源与凭据。** 主流字段为 `mainUrl, mainUsername?, mainPassword?`，子流为 `subUrl?, subUsername?, subPassword?`。允许 `rtsp://` 和 `rtsps://`，包括 RFC1918 摄像机。回环、未指定和链路本地地址会被拦截。编辑时省略未变更的 URL，可使用 `keepMainPassword`、`keepSubPassword` 复用对应源凭据。清空 `subUrl` 可移除子流。脱敏 URL 仅供展示。每次变更摄像机画质、音频编码或子流后，可调用重测。

**状态字段。**

| 对象 | 字段与单位 |
| --- | --- |
| `engine` | `status` 为 `stopped / starting / running / failed`；`pid`、`uptimeSec`、`version`、`rssBytes`、`cpuPercent`、`lastError`、`poolReady`、`storageConfigured`、`recordingCount`、`activeCameraCount`。CPU 以单核为 100%。无进程或无采样时指标可为 null |
| `storage` | `recordingDir, poolRoot, poolReady, poolTotalBytes, poolFreeBytes, recordingsBytes, retentionDays, diskThresholdPercent, diskThresholdNotice, deviceTimeZone, segmentSeconds, archiveLayoutAvailable, updatedAt`。路径为机主数据池逻辑路径，容量单位为字节；容量/计数缓存 30 秒，无法读取时可为 null |
| `cameras[]` | `id, name, enabled, recordingEnabled, online, recording, mainUrlMasked, subUrlMasked, hasMainCredentials, hasSubCredentials, audioEnabled, probed, archiveChannel, archiveDirectory, archiveLayoutAvailable`。档案通道编号稳定，历史目录映射不会因摄像头改名丢失 |
| `probed` | `probedAt, main, sub, error`。每路 StreamProbe 含 `available, videoCodec, width, height, fps, audioCodec, audioSampleRate, audioChannels, error`。采样率单位为 Hz，无音轨或没有测量值时字段可为 null |
| `capabilities` | `hasFfmpeg, ffmpegVersion, mediaBasePath, downloadBridge, officialIpcNotice`。下载桥声明 `androidNormalDownload, windowsMicroApp, browserHttp` 三个布尔字段，客户端仍需调用各自的文件下载接口 |

**录像库。** 首次选择机主 `data/` 下的专用空目录。同一个已登记的录像库可以再次选择。默认保留 30 天，数据池使用阈值为 85%；可分别设置为 1–3650 天及 50–99 的整数。提交前显示服务返回的 `diskThresholdNotice`，引擎会按保留期和磁盘占用清理库内录像。切换录像库后，时间轴和下载授权只作用于当前库。目录未选择或数据池未挂载时无法启动引擎。

## 时间轴与下载

| 方法与路径 | 查询或 JSON | 结果 |
| --- | --- | --- |
| GET `/api/recordings/days` | `cameraId, month=YYYY-MM` | `cameraId,month,days,deviceToday,deviceTimeZone,deviceUtcOffsetMinutes` |
| GET `/api/recordings/bounds` | `cameraId` | 返回已索引录像的 `firstStart,lastEnd`，无录像时均为 null |
| GET `/api/recordings/coverage` | `cameraId,from,to` | 返回可跨自然日的着色区间 `coverage[{startTime,endTime}]` |
| GET `/api/recordings/locate` | `cameraId,at`，旧原生入口使用 `from` | 返回覆盖该时刻或其后首份录像的 `segment`，到末尾时为 null |
| GET `/api/recordings/list` | `cameraId,date,page,pageSize`，可选 `hour,minute` | NAS 自然日内按开始时间和 ID 稳定排序，返回 `segments,total,totalPages,page,from,to`。页长为 20、50 或 100，指定分钟时须同时指定小时 |
| POST `/api/recordings/delete-request` | `{cameraId,recordingId}` | 为该记录申请短时有效的 `confirmationId` |
| POST `/api/recordings/delete-confirm` | `{confirmationId}` | 一次确认后返回 `{recordingId,deleted:true}`。插件从列表、时间轴和媒体入口排除该文件，并保留原文件 |
| GET `/api/recordings/timeline` | `cameraId, date=YYYY-MM-DD` 或 `cameraId, from, to`；可选 `limit`（默认100，最多200）、`cursor` | `cameraId,from,to,segments,coverage,gaps,totalRecordings,nextCursor,hasMore` 及设备日历信息 |
| POST `/api/recordings/prepare-download` | `{recordingId,mode:"original"}` 或 `{recordingId,mode:"compat_aac"}` | `{ok,fileServicePath,filename,size,mtime,mimeType,browserDownloadUrl}` |
| POST `/api/recordings/prepare-playback` | `{cameraId,from,to}`，RFC3339，最多10分钟 | 准备任务，见下文 |
| POST `/api/recordings/prepare-export` | `{cameraId,from,to}`，同上 | 准备独立 MP4；不改写原片 |
| GET `/api/recordings/preparations/<jobId>` | 无 | 当前任务状态及可用结果 |
| POST `/api/recordings/cancel-preparation` | `{jobId}` | 释放本次调用的订阅；其他观看者仍可继续 |

`date` 和 `month` 按配置的 NAS 时区解释，前端使用服务返回的真实日期范围。显式 `from`、`to` 使用带时区的 RFC3339，构造查询时使用 `URLSearchParams` 编码时区正号。返回区间左闭右开，包含跨过起点的已封口片段。单次时间轴范围最多48小时；概览覆盖完整查询范围，明细按起点及ID分页。下一页保持同一相机和范围，将不透明的 `nextCursor` 作为 `cursor` 或其别名 `seq` 传回。工作台使用 `seq`，可通过既有 Hub 原生入口翻页；该入口使用默认页长 100。新版 Hub 原生入口也透传 `limit` 和 `cursor`。

每个 `segments[]` 包含 `id, cameraId, startTime, endTime, durationSec, fileSize, videoCodec, audioCodec, audioKnown, audioSampleRate, audioChannels, finalized, displayName, playUrl, aacHlsUrl, downloadUrl`。日历和列表只读索引，不逐片检查文件或解析音轨；未知音频为 `audioKnown:false` 及 null，不能解释为无声。外部删除可能使索引短暂陈旧，真正播放/下载时仍检查库根、相机目录、文件身份、符号链接和大小。时间戳为 RFC3339，长度单位分别为秒和字节。媒体 URL 相对**工作台根目录**，例如 `media/recordings/<id>/file?download=0`。

下载仅接受 `recordingId`。返回的 `fileServicePath` 形如 `/pool0/data/CameraRecordings/<cameraId>/clip.mp4`，`mtime` 为 Unix 整秒。Android 将该路径传入 `normal_download` 的 `pathList`，Windows micro-app 向客户端文件服务 `/cgi-bin/luci/filemgr/get_pool_info` 发送经过认证的 JSON POST 请求（请求体为 `{}`），用返回的 `data.webDAV.alias_root` 拼接同一逻辑路径，再调用宿主下载。普通浏览器使用 `browserDownloadUrl`。`compat_aac` 生成可供文件服务访问的 MP4，保存在录像库的 `NVR-Exports/`。重启后如需浏览器兼容下载，应重新调用准备接口。

上述单原片接口保持不变；范围导出使用独立的 `prepare-export`。前端下载分派结果使用 `state:called/acknowledged/failed`，这些不是准备接口的任务状态。Android 1.2秒无回调为 `called`，表示“已调用，待客户端确认”，不会自动再次提交下载；收到未报告失败的回调为 `acknowledged`，只证明桥接方已响应，仍不能证明原生任务已创建或文件已完整保存。浏览器和Windows下载器调用也为 `called`。页面提示、桥回调和实际落盘须分别观察。已封口原片直接复制，无需为了友好名称再生成副本。

### 有限范围准备

准备响应含 `jobId,state,requestedRange`。状态为 `queued/running/ready/failed/cancelled`；失败携带 `error:{code,message}`。`ready` 才发布完整可取的媒体资源，并返回 `actualRange,entries,gaps,overlaps,durationSeconds`。每个 entry 有 `recordingId,startTime,endTime,mediaStartSec,mediaEndSec`；`gaps` 和 `overlaps` 均为 `{startTime,endTime}` 数组。关键帧可能扩展选区，录像缺口不填充假画面，时间戳重叠仍保留原有画面。原片ID仅用于高亮/操作，不驱动每片重建播放器。

播放结果另含 `mediaUrl`，是静态 HLS VOD 清单；导出结果另含 `download`，字段与单原片准备一致。导出前实际核对各段编码、轨道与初始化参数，不能无条件把不同编码拼成一个 MP4。请求范围、实际范围、缺口、重叠和可播放时长是独立字段；`durationSeconds` 不是墙钟范围长度。当前界面提供起止选择，显示实际导出范围及空档提示；重叠至少1秒时还提示保留重叠画面，并未单独渲染 `durationSeconds`。

历史回放要求引擎运行，首次打开保持暂停。播放器根据播放进度和倍速提前准备、缓冲下一个 HLS 范围，跨段后释放旧订阅。拖动时间轴时中心线固定，松手并停止操作 2 秒后按 NAS 时间定位，空档吸附到下一段开头。手动定位、跨日和自动连播均保留播放或暂停状态、倍速和静音设置。日期条可选最近 30 个自然日，点选后定位当日首段。时间轴可跨午夜连续拖动，有效边界为这 30 个自然日内首个可播放时刻和末份录像的结束时刻。更早的录像可在录像管理中按日期查找和播放。

历史回放的全屏按钮位于声音按钮右侧。全屏保留视频、时间轴与播放控制，退出后沿用当前的播放进度。

录像管理独立提供单份原始 MP4 的播放、下载、范围导出和记录删除。桌面日期筛选支持直接键入，也可展开该字段的全部有效值，日的范围由所选年月决定。窄屏通过滚轮选择。关闭小时筛选也会关闭分钟筛选，按整天查询。原片读取及列表查询可在引擎停止时使用。请求删除后，用户在该行确认才会执行。重新扫描时继续排除该文件，后续由机主通过 NAS 文件管理器处置原片。

一个重任务工作线程，最多4个排队任务；相同源身份和范围共享准备，取消仅释放该调用的引用。排队超过30秒或处理超过180秒会失败，单个 FFmpeg 最多120秒。范围最多256份原片，单次准备预算128MiB，缓存总量512MiB；预算不足时要求缩短范围。命中的缓存不经过 FFmpeg 长锁，活动资源有租约，退出后的无引用资源可被回收。任务不访问20分钟后过期；进程重启后需重新准备。

### 原片档案

带 `humanArchive` 能力标记的受管引擎直接写入 `01-门口/2026-12-01/14时/` 等真实目录；完成文件名包含日期、实际起止时间、通道/名称和UTC偏移。同名追加可读序号，不覆盖旧文件。摄像头改名只改变后续归档，历史路径按映射访问；旧的 cameraId 日期桶仍可读取和恢复。内部ID保留在程序索引，普通用户无需读数据库寻找原片。

默认仍为30秒目标网格，在可用关键帧切段，不能保证边界恰为整秒。两分钟档需要本地验证最新可回看延迟及资源后再放行，界面当前不提供提前启用。完整 MP4 仍需封口后才能回看，直播不替代最近一分钟的历史回看。

## 流式媒体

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
| 400 `INVALID_INPUT / INVALID_REQUEST / NVR_INVALID_QUERY / NVR_INVALID_RANGE` | 指出字段、日期或时间区间错误。所有写操作只发送本契约列出的字段 |
| 401 `UNAUTHORIZED`；403 `INVALID_CSRF_TOKEN / CROSS_ORIGIN_DENIED / IDENTITY_FORBIDDEN` | 从有效工作台入口重新取得插件会话 |
| 403 `MEDIA_FORBIDDEN / NVR_MEDIA_FORBIDDEN / RTSP_HOST_DENIED` | 媒体授权或源地址不可用。HTTP 媒体、HEAD 与 WebSocket 握手还可能仅返回 HTTP 状态 |
| 404 `CAMERA_NOT_FOUND / NVR_RECORDINGS_EMPTY / NVR_EXPORT_MISSING / NOT_FOUND` | 刷新相机、时间轴或已准备的下载 |
| 409 `STORAGE_NOT_CONFIGURED / LIBRARY_NOT_EMPTY / DATA_POOL_OWNER_UNKNOWN`；503 `DATA_POOL_NOT_READY` | 展示存储状态及服务错误，待机主选择目录或数据池恢复 |
| 409 `STREAM_UNAVAILABLE / NVR_CACHE_LIMIT / NVR_MEDIA_BUSY / NVR_EXPORT_CONFLICT` | 检查源、音轨开关、缓存空间或活动播放，请求可重新发起 |
| 409 `CAMERA_CHANGED`；503 `ENGINE_STOPPING` | 探测期间配置已变化，刷新后重试；服务正在退出时等待重新启动 |
| `ENGINE_MISSING / ENGINE_START_FAILED / ENGINE_STATE_UNAVAILABLE / ENGINE_UNAVAILABLE / ENGINE_API_FAILED` | 显示现场错误及 `engine.lastError`，重新查询引擎状态 |
| `NVR_INDEX_UNAVAILABLE / NVR_PLAYLIST_UNAVAILABLE / NVR_PLAYLIST_LIMIT / NVR_LIVE_UNAVAILABLE` | 刷新时间轴、重试当前播放或缩小 VOD 查询窗口 |
| `FFMPEG_UNAVAILABLE / FFMPEG_FAILED / FFMPEG_TIMEOUT` | 提示兼容处理失败，可选择下载原片 |

## 运行与验收边界

- 程序位于 `/data/plugin/nvr/current`。状态、私有凭据、受管配置和 SQLite 索引位于 `/data/backup/plugins/nvr/state`。systemd 在服务自己的挂载命名空间中提供可遍历的状态目录入口。引擎以机主 UID、主 GID 和附属组运行，umask 为 0007。程序卸载和配置清理均保留数据池录像及导出的文件。
- 网关监听专用 Unix socket；`127.0.0.1:18124` 仅探活，引擎内部 API 使用 `127.0.0.1:18125`。v0.15.0 还有独立的 `127.0.0.1:6060` pprof，网关不映射该端口。引擎由固定上游源码和随仓库补丁构建；能力标记与二进制一同打包。未带标记的旧二进制不会被宣称支持新档案布局。GOMEMLIMIT 为384MiB，服务内存上限640M。
- `/usr/bin/ffprobe` 探测各路实际能力。兼容输出通过 `/usr/bin/ffmpeg` 复制视频并处理音频。VOD 缓存位于池内 `.xiaomi-plugin-hub-staging/<owner>/nvr-cache`，容量上限 512 MiB，按最近访问回收。AAC 直播最多并行两路，空闲 30 秒后回收。
- 旧版隔离 Linux 签名包安装、同版本 AMD64 合成RTSP及浏览器巡检证据继续保留，但不冒充本轮新行为通过。
- 用户提供的 Phase 0 B 已覆盖真实RP05 ARM64单路录像、权限/rename、真实PCMA→AAC、官方App蜂窝合成媒体，以及Android局域网/Windows已测会话的大文件实际落盘。范围见 [NVR_LOCAL_ACCEPTANCE.md](NVR_LOCAL_ACCEPTANCE.md) 与证据摘要，无需重建探针。
- 连播的浏览器验证使用本机隔离 Chrome 和合成 H.264/AAC 录像，覆盖播放进度触发预取、跨午夜、跨空档、暂停定位及资源释放。真实摄像机的编解码支持、NAS 准备耗时和手机端手势体验仍按实际设备分别验收。
