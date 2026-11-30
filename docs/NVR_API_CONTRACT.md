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
| GET `/api/state` | 无 | `engine, storage, cameras, capabilities` |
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
| `storage` | `recordingDir, poolRoot, poolReady, poolTotalBytes, poolFreeBytes, recordingsBytes, retentionDays, diskThresholdPercent, diskThresholdNotice`。路径为机主数据池逻辑路径，容量单位为字节，无法读取时可为 null |
| `cameras[]` | `id, name, enabled, recordingEnabled, online, recording, mainUrlMasked, subUrlMasked, hasMainCredentials, hasSubCredentials, audioEnabled, probed`。配置开关与引擎观察到的在线、录像状态分别展示 |
| `probed` | `probedAt, main, sub, error`。每路 StreamProbe 含 `available, videoCodec, width, height, fps, audioCodec, audioSampleRate, audioChannels, error`。采样率单位为 Hz，无音轨或没有测量值时字段可为 null |
| `capabilities` | `hasFfmpeg, ffmpegVersion, mediaBasePath, downloadBridge, officialIpcNotice`。下载桥声明 `androidNormalDownload, windowsMicroApp, browserHttp` 三个布尔字段，客户端仍需调用各自的文件下载接口 |

**录像库。** 首次选择机主 `data/` 下的专用空目录。同一个已登记的录像库可以再次选择。默认保留 30 天，数据池使用阈值为 85%；可分别设置为 1–3650 天及 50–99 的整数。提交前显示服务返回的 `diskThresholdNotice`，引擎会按保留期和磁盘占用清理库内录像。切换录像库后，时间轴和下载授权只作用于当前库。目录未选择或数据池未挂载时无法启动引擎。

## 时间轴与下载

| 方法与路径 | 查询或 JSON | 结果 |
| --- | --- | --- |
| GET `/api/recordings/days` | `cameraId, month=YYYY-MM` | `{ok,cameraId,month,days:["YYYY-MM-DD", …]}` |
| GET `/api/recordings/timeline` | `cameraId, date=YYYY-MM-DD` 或 `cameraId, from, to` | `{ok,cameraId,from,to,segments:[…],gaps:[{startTime,endTime},…]}` |
| POST `/api/recordings/prepare-download` | `{recordingId,mode:"original"}` 或 `{recordingId,mode:"compat_aac"}` | `{ok,fileServicePath,filename,size,mtime,mimeType,browserDownloadUrl}` |

`date` 和 `month` 按 NAS 当地日历解释。显式 `from`、`to` 使用带时区的 RFC3339，构造查询时使用 `URLSearchParams` 编码时区正号。返回区间左闭右开，包含跨过起点的已封口片段。服务只读查询当前库的 v0.15.0 索引，按至多 48 小时分窗，每批读取 200 条，按起点和 ID 排序。前端无需自行补段或分页拼接。

每个 `segments[]` 包含 `id, cameraId, startTime, endTime, durationSec, fileSize, videoCodec, audioCodec, audioSampleRate, audioChannels, finalized, playUrl, aacHlsUrl, downloadUrl`。只返回索引与本地已封口 MP4 匹配的片段。时间戳为 RFC3339，长度单位分别为秒和字节。媒体 URL 相对**工作台根目录**，例如 `media/recordings/<id>/file?download=0`。按当前客户端基址及工作台前缀解析一次即可。

下载仅接受 `recordingId`。返回的 `fileServicePath` 形如 `/pool0/data/CameraRecordings/<cameraId>/clip.mp4`，`mtime` 为 Unix 整秒。Android 将该路径传入 `normal_download` 的 `pathList`，Windows micro-app 使用客户端提供的 `webDAV.alias_root` 拼接同一逻辑路径。普通浏览器使用 `browserDownloadUrl`。`compat_aac` 生成可供文件服务访问的 MP4，保存在录像库的 `NVR-Exports/`。重启后如需浏览器兼容下载，应重新调用准备接口。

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
- 网关监听专用 Unix socket；`127.0.0.1:18124` 仅探活，引擎内部 API 使用 `127.0.0.1:18125`。官方 v0.15.0 ELF 还注册了独立的 `127.0.0.1:6060` pprof。包内使用官方原件，网关没有映射该诊断端口。GOMEMLIMIT 为 384 MiB，systemd 服务内存上限为 640M。
- `/usr/bin/ffprobe` 探测各路实际能力。兼容输出通过 `/usr/bin/ffmpeg` 复制视频并处理音频。VOD 缓存位于池内 `.xiaomi-plugin-hub-staging/<owner>/nvr-cache`，容量上限 512 MiB，按最近访问回收。AAC 直播最多并行两路，空闲 30 秒后回收。
- 隔离 Linux 环境已从签名包安装服务并校验包内 ARM64 引擎。用同版本 AMD64 引擎采集合成 H.264/G.711 RTSP 源，验证了录像落盘、日期索引、带媒体授权的直播与回放分片，以及原片和 AAC 兼容下载。浏览器巡检覆盖市场内嵌工作台、摄像机配置和录像库选择。
- RP05 的 ARM64 引擎、固件磁盘挂载、真实摄像头、小米官方客户端、LAN HTTPS 和整机重启续录仍待联合验收。同一摄像头的主、子流可能使用不同编码，以本次探测结果为准。
