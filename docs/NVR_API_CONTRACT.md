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
| GET `/healthz` | 无，免插件会话 | `{"ok":true,"service":"xiaomi-nvr"}`。检查插件服务是否应答；引擎和摄像机状态见 `/api/state` |
| GET `/api/state` | 无 | `engine, storage, cameras, capabilities, deviceTimeZone` |
| GET `/api/storage/dirs` | 可选查询 `parent`，首次省略 | `directories: string[]`，供 FolderBrowserModal 浏览 |
| POST `/api/storage/dirs` | `{parent, name}` | `path, directories`，分别为新目录的逻辑路径和刷新后的父目录列表 |
| GET `/api/storage/time-zones` | 无 | `timeZones: string[]`，包含当前配置的时区。当前选中值从 `/api/state` 的 `deviceTimeZone` 读取 |
| POST `/api/storage/config` | 必填 `recordingDir, retentionDays, diskThresholdPercent`。可选 `segmentSeconds, deviceTimeZone` | `storage`。原片目标时长为 30 至 600 整秒，时区选自上面的列表。省略任一可选字段会保留其已有值 |
| POST `/api/engine/action` | `{action}`，取 `start`、`stop` 或 `restart` | `engine`，之后重新查询状态观察进程和摄像机 |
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

在「存储与引擎」保存后，正在运行的引擎会重新载入设置，已停止的引擎在下次启动时使用新设置。原片按关键帧封段，实际片长可能偏离目标时长。修改插件时区会改变后续归档的日期与文件名，也会改变回看日历、筛选和导出的时间显示。历史原片保留原来的路径与文件名。

摄像机卡片中，「录像规则」列出该机的 `recordingRules`。规则名称去除首尾空格后为 1–32 个字符，可用字母、数字、普通空格、连字符和下划线。每条规则至少选择一个星期，`weekdays` 中 1 为周一、7 为周日。`start` 和 `end` 都使用两位小时和分钟，起点包含、终点不包含，只有终点可以为 `24:00`。跨日时分别在开始日和次日建立两条规则，例如每日夜间录像可设为每日 `23:00–24:00` 和 `00:00–06:00`。

引擎按配置的录像时区匹配星期和时间。录像总开关开启时，无规则表示全天允许录像，有规则时命中任一条即可进入允许时段。总开关关闭时仍可编辑规则和模式。删除最后一条规则时，面板会提示该摄像机的录像模式将全天生效，确认后删除。已有原片保留。

每台摄像机默认使用持续录像，灵敏度默认为中。在录像模式菜单选取灵敏度会同时选中画面变动录像。手机端点确定后应用，收起的菜单显示已保存档位。画面变动录像在允许时段内监听画面，触发时写入此前已缓冲的约 10 秒原始音视频。画面继续变动时持续录像，最后一次变动后保留 30 秒。音轨遵循摄像机的音频开关。刚启用、重新连接或刚进入录像时段时，可回溯的内容从该次开始监听起算。状态中的 `motionListening` 表示正在等待变动，`recording` 表示正在写入原片。

检测复用主码流，把可独立解码的关键帧缩成 160 × 120 灰度图。引擎先补偿曝光和局部亮度变化。画面大范围变亮、变暗或偏色时，引擎从相隔较远的区域估计共同的灰度变化，抑制这类变化及曝光跳变时保持原亮度的时钟底板。它仍在同一帧检查经过的物体，四角也参与检测。

低档要求较大的一片画面出现明显变化。高档还会匹配小目标在旧位置消失、新位置出现的一对亮斑或暗斑。两个位置都要有局部对比度，零散噪点和走时数字的细笔画较难触发录像。

每路摄像机在监听期间根据近期灰度图分区估计噪声。相邻帧已经能确认的运动立即触发；变化较弱时，引擎还会比较一小段时间内物体两侧边缘的移动趋势。稳定区域可以识别更弱的移动，噪声大的区域需要更明显的变化。三档灵敏度仍由机主选择。学习状态只存在当前监听会话的内存里。可在 Windows 或 Linux 电脑上用[运动检测评测工具](../scripts/nvr-motion-eval/README.md)将生产判定与 ViBe 对照。

高档最短取样间隔为 450 毫秒，中、低档为 900 毫秒。实际取样还取决于摄像机的关键帧间隔。目标若仅在两次采样之间短暂出现，或在缩图上小到难以辨认，仍可能漏录。原片从可解码的关键帧开始，码率很高或多路预录缓冲已满时，预录可能短于 10 秒。

离线验收将实际写出的 MP4 解码后与标注视频对齐。在 Linux 高灵敏度、10 fps 的受控 RTSP 重放中，12 × 18 像素的小目标和以每秒 4 像素移动的 24 × 32 像素目标各有两段动作，两组均直接触发 2/2 次。4 秒 GOP 的另一组仅直接触发 1/2 次。按原片逐帧核对，三组各自的 5.7 秒标注动作全部录到，合计 171/171 帧。静止场景单次亮度阶跃的 18 秒标注内没有写出原片。现场长期误报率及漏录率仍需按实际摄像机录像标注统计。[录像覆盖率测量方法](../scripts/nvr-motion-eval/README.md#实际录像覆盖率)

受管引擎在原片封口后保留轻量的 MP4 结构和时长抽检。后台不会因本次事件结束而另起一次整段视频解码。

**源与凭据。** 主流字段为 `mainUrl, mainUsername?, mainPassword?`，子流为 `subUrl?, subUsername?, subPassword?`。允许 `rtsp://` 和 `rtsps://`，包括 RFC1918 摄像机。回环、未指定和链路本地地址会被拦截。编辑时省略未变更的 URL，可使用 `keepMainPassword`、`keepSubPassword` 复用对应源凭据。清空 `subUrl` 可移除子流。脱敏 URL 仅供展示。每次变更摄像机画质、音频编码或子流后，可调用重测。

**状态字段。**

| 对象 | 字段与单位 |
| --- | --- |
| `engine` | `status` 为 `stopped / starting / running / failed`；`pid`、`uptimeSec`、`version`、`rssBytes`、`cpuPercent`、`lastError`、`poolReady`、`storageConfigured`、`recordingCount`、`activeCameraCount`。CPU 以单核为 100%。无进程或无采样时指标可为 null |
| `storage` | `recordingDir, poolRoot, poolReady, poolTotalBytes, poolFreeBytes, recordingsBytes, retentionDays, diskThresholdPercent, diskThresholdNotice, deviceTimeZone, segmentSeconds, archiveLayoutAvailable, updatedAt`。路径为机主数据池逻辑路径，容量单位为字节；容量/计数缓存 30 秒，无法读取时可为 null |
| `cameras[]` | `id, name, enabled, recordingEnabled, recordingMode, motionSensitivity, recordingRules, online, recording, motionListening, mainUrlMasked, subUrlMasked, hasMainCredentials, hasSubCredentials, audioEnabled, probed, archiveChannel, archiveDirectory, archiveLayoutAvailable`。档案通道编号稳定，历史目录映射不会因摄像头改名丢失 |
| `probed` | `probedAt, main, sub, error`。每路 StreamProbe 含 `available, videoCodec, width, height, fps, audioCodec, audioSampleRate, audioChannels, error`。采样率单位为 Hz，无音轨或没有测量值时字段可为 null |
| `capabilities` | `hasFfmpeg, ffmpegVersion, mediaBasePath, downloadBridge, officialIpcNotice`。下载桥声明 `androidNormalDownload, windowsMicroApp, browserHttp` 三个布尔字段，客户端仍需调用各自的文件下载接口 |

**录像库。** 首次选择机主 `data/` 下的专用空目录。同一个已登记的录像库可以再次选择。默认保留 30 天，数据池使用阈值为 85%；可分别设置为 1–3650 天及 50–99 的整数。提交前显示服务返回的 `diskThresholdNotice`，引擎会按保留期和磁盘占用清理库内录像。切换录像库后，时间轴和下载授权只作用于当前库。目录未选择或数据池未挂载时无法启动引擎。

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
| GET `/api/recordings/timeline` | `cameraId, date=YYYY-MM-DD` 或 `cameraId, from, to`；可选 `limit`（默认100，最多200）、`cursor` | `cameraId,from,to,segments,coverage,gaps,totalRecordings,nextCursor,hasMore` 及设备日历信息 |
| POST `/api/recordings/prepare-download` | `{recordingId,mode:"original"}` 或 `{recordingId,mode:"compat_aac"}` | `{ok,fileServicePath,filename,size,mtime,mimeType,browserDownloadUrl}` |
| POST `/api/recordings/prepare-playback` | `{cameraId,from,to,continuous?}`，RFC3339，最多10分钟 | 准备任务，见下文 |
| POST `/api/recordings/prepare-export` | `{cameraId,from,to}`，同上 | 准备独立 MP4；不改写原片 |
| GET `/api/recordings/preparations/<jobId>` | 无 | 当前任务状态及可用结果。订阅编号不存在或已过期时返回 HTTP 404（`NVR_PREPARATION_MISSING`） |
| POST `/api/recordings/cancel-preparation` | `{jobId}` | 释放本次调用的订阅，返回 `jobId,state:"cancelled"`。其他观看者仍可继续 |

`date` 和 `month` 按配置的 NAS 时区解释，前端使用服务返回的真实日期范围。显式 `from`、`to` 使用带时区的 RFC3339，构造查询时使用 `URLSearchParams` 编码时区正号。返回区间左闭右开，包含跨过起点的已封口片段。单次时间轴范围最多48小时；概览覆盖完整查询范围，明细按起点及ID分页。下一页保持同一相机和范围，将不透明的 `nextCursor` 作为 `cursor` 或其别名 `seq` 传回。工作台使用 `seq`，可通过既有 Hub 原生入口翻页；该入口使用默认页长 100。新版 Hub 原生入口也透传 `limit` 和 `cursor`。

每个 `segments[]` 包含 `id, cameraId, startTime, endTime, durationSec, fileSize, videoCodec, audioCodec, audioKnown, audioSampleRate, audioChannels, finalized, displayName, playUrl, aacHlsUrl, downloadUrl`。日历和列表只读索引，不逐片检查文件或解析音轨；未知音频为 `audioKnown:false` 及 null，不能解释为无声。在文件管理器移走原片后，列表可保留原记录，机主可通过失效记录清理解除追踪。播放及下载时仍检查库根、相机目录、文件身份、符号链接和大小。时间戳为 RFC3339，长度单位分别为秒和字节。媒体 URL 相对**工作台根目录**，例如 `media/recordings/<id>/file?download=0`。

单片下载请求只接受 `recordingId` 和 `mode` 两个字段，两者均为必填。`original` 返回原片，`compat_aac` 接受不超过 10 分钟的原片，生成的 MP4 保存在录像库的 `NVR-Exports/`。返回的 `fileServicePath` 以 `/pool0/data/` 开头，`mtime` 为 Unix 整秒。Android 将该路径传入 `normal_download` 的 `pathList`，Windows micro-app 向客户端文件服务 `/cgi-bin/luci/filemgr/get_pool_info` 发送经过认证的 JSON POST 请求（请求体为 `{}`），用返回的 `data.webDAV.alias_root` 拼接同一逻辑路径，再调用宿主下载。普通浏览器使用 `browserDownloadUrl`。重启后如需浏览器兼容下载，应重新调用准备接口。

上述单原片接口保持不变；范围导出使用独立的 `prepare-export`。前端下载分派结果使用 `state:called/acknowledged/failed`，这些不是准备接口的任务状态。Android 1.2秒无回调为 `called`，表示“已调用，待客户端确认”，不会自动再次提交下载；收到未报告失败的回调为 `acknowledged`，只证明桥接方已响应，仍不能证明原生任务已创建或文件已完整保存。浏览器和Windows下载器调用也为 `called`。页面提示、桥回调和实际落盘须分别观察。已封口原片直接复制，无需为了友好名称再生成副本。

### 有限范围准备

准备响应含 `jobId,state,requestedRange`。状态为 `queued/running/ready/failed/cancelled`；失败携带 `error:{code,message}`。`ready` 才发布完整可取的媒体资源，并返回 `actualRange,entries,gaps,overlaps,durationSeconds`。每个 entry 有 `recordingId,startTime,endTime,mediaStartSec,mediaEndSec`；`gaps` 和 `overlaps` 均为 `{startTime,endTime}` 数组。关键帧可能扩展选区，录像缺口不填充假画面，时间戳重叠仍保留原有画面。原片ID仅用于高亮/操作，不驱动每片重建播放器。

时间轴传入 `continuous: true`。同一窗口可以包含多条录像。由纯视频切换为音视频或反向切换时，当前清单在交界前结束，`entries`、`actualRange` 和缺口统计只覆盖已交付的部分。响应中的可选字段 `resumeFrom` 是下一窗口的起始时间，客户端从此处准备新的播放器。原片最后一个分片播完后，若索引结束晚于实际画面，续播位置会跨过这段空白，并以期间下一条录像的开头为上限。普通范围回看省略 `continuous` 时仍准备整个请求，范围导出始终处理完整选区。

播放结果另含 `mediaUrl`，是静态 HLS VOD 清单；导出结果另含 `download`，字段与单原片准备一致。导出前实际核对各段编码、轨道与初始化参数，不能无条件把不同编码拼成一个 MP4。请求范围、实际范围、缺口、重叠和可播放时长是独立字段；`durationSeconds` 不是墙钟范围长度。当前界面提供起止选择，显示实际导出范围及空档提示；重叠至少1秒时还提示保留重叠画面，并未单独渲染 `durationSeconds`。

历史回放要求引擎运行，首次打开保持暂停。播放器根据播放进度和倍速提前准备、缓冲下一个 HLS 范围，跨段后释放旧订阅。拖动时间轴时中心线固定，松手并停止操作 2 秒后按 NAS 时间定位，空档吸附到下一段开头。点按时间轴也可预选位置，预选跨午夜时日期栏随目标更新。等待期间可点「取消」或按 Esc 撤销，按 Enter 可立即定位。双指捏合只调节比例尺，松开一指后可继续拖动定位。手动定位、跨日和自动连播均保留播放或暂停状态、倍速和静音设置。日期条展示最近 30 个自然日，仅有录像的日期可点选，点选后定位当日首段。「最近一段」可直接定位末段开头。时间轴可跨午夜连续拖动，有效边界为这 30 个自然日内首个可播放时刻和末份录像的结束时刻。更早的录像可在录像管理中按日期查找和播放。

历史回放控制栏提供播放或暂停、倍速、声音、抓拍与全屏。抓拍保存当前可见画面的 PNG，暂停后也可使用。实时监控、历史回放和原片预览均可单独全屏观看画面。全屏时点按画面暂停或继续。全屏和普通视图的暂停画面共用中央播放图标，白色图形采用 70% 不透明度、1px 黑色描边和柔和光晕。全屏暂停时，右下角的退出图标有深色轮廓和轻微光晕。手机优先请求横屏，视口仍为竖向时将画面顺时针旋转 90°。退出全屏后保留播放状态和回放进度。

录像管理独立提供单份原始 MP4 的播放、下载、范围导出和记录删除。桌面日期筛选支持直接键入，也可展开该字段的全部有效值，日的范围由所选年月决定。窄屏与触屏手机横屏通过滚轮选择。导出卡片与列表可就地选择同一 NAS 日期，切换日期后的在途导出继续使用提交时的范围。关闭小时筛选也会关闭分钟筛选，按整天查询。原片读取及列表查询可在引擎停止时使用。请求删除后，用户在该行确认才会执行。重新扫描时继续排除该文件，后续由机主通过 NAS 文件管理器处置原片。

批量删除的两步都显示当前摄像机。第一级弹窗按所选日期、小时和分钟显示匹配数量，范围与列表分页无关。点「删除」进入第二级，核对 NAS 当地日期、时段及本次数量，勾选确认，倒计时结束后才可提交。批量处理与单条删除一样保留 NAS 上的原始文件。

回放与导出共用一个准备工作线程，最多4个排队任务；相同源身份和范围共享准备，取消仅释放该调用的引用。排队超过30秒或处理超过180秒会失败，单个 FFmpeg 最多120秒。范围最多256份原片，单次准备预算128MiB，缓存总量512MiB；预算不足时要求缩短范围。命中的缓存不经过 FFmpeg 长锁，活动资源有租约，退出后的无引用资源可被回收。任务不访问20分钟后过期；进程重启后需重新准备。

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

### 已测设备与客户端条件

| 环境 | 已观察到的行为与适用条件 |
| --- | --- |
| RP05 固件 1.0.10.499，`fuse.cfs` 存储池 | ARM64 引擎单路录制 HEVC/PCMA，断流恢复后继续录制，正常退出时封口的尾段可解码。以机主身份并保留附属组时，测试目录内同挂载点重命名成功，原厂文件管理器与 SMB 都可访问原片。单份 31.36 秒 PCMA 原片在复制视频并转 AAC 时耗时约 1.51 秒。 |
| Android 官方 App 1.0.10.531 | 蜂窝网络下，640 × 360 合成视频可播放、定位并听到测试音。局域网平板上，宿主下载队列写出约 1.29 GiB 文件，最终 SHA-256 与源文件一致。 |
| 实体手机，机主实测 | 可选择历史录像时间并回放，蜂窝网络下载的文件可保存到手机。切换 Wi-Fi 与蜂窝网络后可恢复播放，跨过原媒体会话到期时间后可续签并播放未缓冲的录像。 |
| Windows 官方客户端 1.0.9.503 | 使用同一微应用内的 HTTP(S) 宿主基址、显式签发的媒体 Cookie 和携带凭据的请求，播放器可读取媒体。宿主队列下载的约 1.29 GiB 测试文件与源文件哈希一致，当次回 NAS 的网络路由未判定。 |

### RP05 录像、回放与导出的资源开销

在正在工作的 RP05 上，每 2 秒采样一次 `xiaomi-nvr.service` 的 cgroup，40.06 秒内共取 21 个点。按单核 100% 计，服务平均 CPU 为 23.44%，进程 RSS 合计的中位数为 110.98 MiB，采样峰值为 146.40 MiB。该窗口归入服务 cgroup 的块设备读取为 0 B，写入为 3,031,040 B（45 次）。这些计数对应当时的后台负载。

另在同一设备用已安装的媒体模块处理一段 16 秒、640 × 360、H.264 视频加 G.711 音频的合成原片。原片长 1,688,060 B，放在 `fuse.cfs` 数据池的临时目录，采用独立索引。下表包含媒体准备和完整读取结果的开销，CPU 核秒统计处理进程与其子进程，RSS 为每 15 毫秒采样的进程合计峰值。

| 操作 | 用时 | CPU 核秒 | 峰值 RSS | 完整读取的媒体 |
| --- | ---: | ---: | ---: | ---: |
| 首次 HLS 回放，G.711 转 AAC | 1.395 秒 | 1.218 | 46.35 MiB | 1,618,777 B |
| 同一段的缓存回放 | 0.111 秒 | 0.102 | 30.00 MiB | 1,618,777 B |
| 兼容 MP4 导出并读取 | 1.313 秒 | 1.119 | 45.47 MiB | 1,618,619 B |

首次回放和导出各启动一个 FFmpeg 进程，缓存回放直接读取已有分片。该次合成负载在进程级块 I/O 计数中均显示 0 B，现有采样无法将 `fuse.cfs` 后端的物理盘 I/O 单独归入这三次操作。

### 按改动复测

- **原片归档与权限**　用独立测试目录录制并封口，在 NAS 文件管理器按摄像机、日期、小时找到可解码原片，核对文件时间与插件索引。修改切段或归档逻辑时，覆盖非整分启动、重连及跨日，检查新旧片段之间的间隔和最新录像可回看的延迟。
- **连续回放与定位**　在引擎运行时从正式入口播放带音轨的录像，至少跨两个原片边界，检查实际声画、时间定位及下一段预取。播放中与暂停时分别拖动时间轴，停手两秒后核对目标位置、倍速、声音和播放状态。并发准备或导出的改动还应检查过期任务的释放及此时正在生成的录像是否有缺口。
- **蜂窝媒体与下载**　通过关闭 Wi-Fi 且未连家庭 VPN 的官方手机客户端验证蜂窝入口。续签测试要跨过媒体会话的 `expiresAt` 并播放尚未缓冲的片段。原片下载和跨片段导出分别核对宿主任务、实际文件与离线解码，原片另可与 NAS 源文件比对 SHA-256。
