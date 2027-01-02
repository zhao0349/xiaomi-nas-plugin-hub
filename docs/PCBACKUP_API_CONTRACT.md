# PC 增量备份插件 API

工作台用于管理已配对的 Windows 设备与单向增量备份任务；Windows 伴侣在电脑本地获得目录授权后，会主动经 HTTPS 连接 NAS、扫描变化并上传分片（恢复文件时直接从 NAS 目标目录读取即可）。伴侣安装、证书固定与本地过滤规则见 [Windows 伴侣指南](PCBACKUP_COMPANION.md)。

## 入口与认证

- **工作台管理通道**：前端从工作台 HTML 的 `plugin-base-path`、`session-token` 和 `csrf-token` 读取当前入口与凭据（例如市场入口为 `/plugin/<uid>/pluginhub/apps/pcbackup`，局域网入口另需 Hub 登录会话）。读请求使用 `X-Pcbackup-Session` 或 `xiaomi_pcbackup_session` Cookie，写请求则须同时携带 `X-CSRF-Token` 并提交 JSON 对象。
- **伴侣出站通道**：伴侣默认基于配对串中 NAS HTTPS 地址下的 `/apps/pcbackup` 发起请求，握手后先校验服务端 TLS 叶证书 SHA-256 指纹再提交一次性配对码；兑换设备令牌后，后续请求使用 `Authorization: Bearer <deviceToken>` 并仅放行下表 8 组精确的 HTTP 方法与路径组合（拒绝浏览器 `Origin` 与跨站请求，与机主网页会话严格隔离）。
- **通用响应约定**：成功 JSON 包含 `ok: true`，业务错误通常返回 `ok: false, errorCode, error`；`GET /healthz` 与 `GET /api/health` 仅反映插件服务本身存活状态，不代表 Windows 客户端在线或备份任务已完成。

正式安装的 `xiaomi-pcbackup.service` 从 `/data/plugin/pcbackup/current` 运行，经 `/run/xiaomi-pcbackup/http.sock` 接收代理流量，回环端口 `9303` 仅作探活；任务元数据与断点状态默认保存于 `/data/backup/plugins/pcbackup/state`，实际备份文件则写入各任务指定的 NAS 目标目录。

## 工作台管理接口

| 方法与路径 | 输入 | 成功响应或行为 |
| --- | --- | --- |
| GET `/api/status`、GET `/api/jobs` | 无，或 `/api/jobs?mode=full` / `/api/jobs?mode=light` | 无参及 `mode=full` 均返回完整 7 字段（`poolReady, jobs, devices, directories, lanTlsCertSha256, lanTlsPort, companionRelease`），数据池未就绪时目录数组为空，发行信息以 `companionRelease.available` 指示当前是否有可用下载。传入 `?mode=light` 时跳过 NAS 目录扫描以及证书和发行清单读取，仅返回纯内存读取的 `jobs, devices`；其余 `mode` 值或重复参数返回 400 `INVALID_MODE` |
| GET `/api/companion/devices` | 无 | `devices[]` 含设备标识、名称、版本、`lastSeenAt, online, revoked, authorizedSources`。通常每 30 秒心跳，在线判定窗口为 90 秒 |
| POST `/api/companion/pairings` | `{nasUrl?, label?}`；显式地址为纯 `https://host[:port]`，省略时根据当前 Host 与 LAN TLS 端口构造 | `pairingId, nasUrl, certSha256, expiresAt, ttlSec, pairingBundle`。配对串以 `XMHUB-PAIR-V1:` 开头，有效期 600 秒，只能兑换一次 |
| POST `/api/companion/devices/revoke` | `{deviceId}` | `device`；设备令牌失效，已备份文件保留 |
| GET `/api/directories` | 可选查询 `parent` | `directories[]` 包含所选父目录自身及可见的直属子目录，省略 `parent` 时从机主数据根列起 |
| POST `/api/directories/mkdir` | `{parentPath?, name}` | `path, directories`；省略父目录时使用机主数据根 |
| POST `/api/jobs` | `{deviceId, sourceId, nasTargetPath, schedule?, retentionPolicy?}` | `job`；源目录从该设备已授权的 `sourceId` 中选择，目标位于机主数据目录。周期为 `manual / 15m / 1h / 6h / 24h`，默认 `6h`。可选 `retentionPolicy` 支持 `{mode: "off" \| "count" \| "days", maxVersions?, retentionDays?}`，省略时默认 `off` |
| POST `/api/jobs/retention` | `{jobId, retentionPolicy}` | `job, prunedCount`；更新该任务的历史版本保留策略（`off` 仅停用后续归档且不删除已有历史、`count` 保留最近 1–1000 个版本、`days` 保留最近 1–3650 天），仅在 `count` / `days` 模式下按新策略修剪过期归档版本并刷新占用统计 |
| GET `/api/jobs/browse` | 查询 `jobId`，可选 `path`（相对目录路径）与 `includeDeleted=1` | `jobId, path, nasTargetPath, entries[]`；列出 NAS 备份目标目录中的当前子目录/文件及（当 `includeDeleted=1` 时）存在历史版本的已删除项，隐藏 `.xiaomi-pcbackup-staging` 与 `.xiaomi-pcbackup-versions` |
| GET `/api/jobs/versions` | 查询 `jobId, relPath` | `jobId, relPath, current, versions[]`；返回当前活动文件状态（`exists, size, mtime, sha256`）以及按归档时间倒序排列的历史版本列表（含 `versionId, size, sha256, archivedAt, reason, generation, available`） |
| GET `/api/jobs/download` | 查询 `jobId, relPath`，可选 `versionId` | 以 64 KiB 流式分块响应返回当前备份文件或指定历史版本，响应头包含 `Content-Disposition: attachment` 与 `X-Content-Type-Options: nosniff`，拒绝符号链接及越界路径 |
| POST `/api/jobs/restore` | `{jobId, relPath, versionId?, targetMode?, targetDir?}` | `restoredPath, size, sha256, job`；`targetMode` 支持 `original`（恢复回备份目录原路径，若开启版本保留且原路径存在文件则先归档 `pre_restore` 快照，并在发布成功后再按策略修剪）或 `custom`（恢复到经沙箱校验的 NAS `targetDir`） |
| POST `/api/jobs/action` | `{jobId, action}`；支持 `pause / resume / trigger / full_verify / delete` | 除删除返回 `deletedJobId` 外均返回 `job`。手动触发和完整校验写入 `pendingCommand`，由伴侣接收并确认。删除任务仅解绑任务记录，完整保留已落盘备份文件、`.xiaomi-pcbackup-versions/` 历史 `.ver` 及可读映射索引 |
| GET、POST `/api/select-folder` | 无 | 固定返回 403 `NAS_SELECT_FOLDER_FORBIDDEN` 和 `deviceScope: "nas"`。Windows 源目录在伴侣上选择 |

`job.id` 是后续操作的 `jobId`。工作台可展示 `deviceId, sourceId, sourcePath, nasTargetPath, phase, status, percent, transferredBytesText, reportSummary, lastSyncAt, retentionPolicy, retentionLabel, versionArchiveBytes, versionArchiveBytesText, versionArchiveCount`。`lastSyncAt` 是显示文本；配对到期时间 `expiresAt`、设备最近心跳 `lastSeenAt`、心跳响应 `serverTime` 和传输会话 `createdAt` 均为 Unix 秒。本机暂停看 `localPaused`，设备授权看 `deviceRevoked`。服务端以 `serverConfirmedCompleted` 表示提交完成，传输达到 100% 仍可能处于 `confirming`。开启历史版本保留的任务在 `commit` 覆盖已有文件前（以及 `plan.mode="full"` 明确生成删除计划并归档删除前），会先将旧版本通过硬链接（跨设备时流式原子复制）归档至任务目录下的隐藏目录 `.xiaomi-pcbackup-versions/` 并同步维护按任务独立的可读映射 `index-<jobId>.json` 及多任务汇总索引 `index.json`（与 `manifests/{job_id}-versions.json`），在每次成功提交后按保留策略自动修剪过期版本而不影响活动备份镜像；停用保留策略（`mode: "off"`）仅停止归档新版本而不主动清理已有历史，删除任务仅解绑而不删历史 `.ver` 与映射索引（同目录新建其他任务时不会覆盖原任务独立映射，也不纳入新任务裁剪范围）。注意当前 Windows 伴侣默认使用 `batch` 模式、未列出的文件不视为删除，因此 Windows 伴侣端暂不自动触发删件归档（删件归档仅适用于显式 `full` 模式）。上述版本策略与浏览/下载/恢复接口仅限工作台机主会话访问，伴侣令牌访问一律返回 HTTP 403 `COMPANION_ROUTE_FORBIDDEN`。新建子目录及创建备份任务时自动创建的新 NAS 目录段，均执行跨平台命名校验（拒绝 `/ \`、控制及不可见字符、`< > : " | ? *`、以 `.` 开头的隐藏目录、首尾空白与尾随点号、Windows 保留设备名，以及超过 120 字符或 UTF-8 超过 255 字节的名称），同级存在仅大小写不同的项目时返回 409 `SUBFOLDER_CASE_CONFLICT`。

## 伴侣配对、轮询和上传

下列接口均返回 HTTP 200 成功 JSON。除兑换外都校验设备令牌；任务和传输会话还校验设备归属。`plan / chunk / commit` 在管理通道也接受已认证的插件会话和 CSRF。

| 方法与路径 | 输入 | 结果 |
| --- | --- | --- |
| POST `/api/companion/exchange` | `{pairCode, deviceName, clientVersion?, protocolVersion?, authorizedSources?}`，当前协议版本为整数 1 | `deviceId, deviceToken, deviceName, protocolVersion, ownerId, pollIntervalSec`。服务器仅持久化设备令牌摘要 |
| POST `/api/companion/heartbeat` | `{deviceName?, clientVersion?, authorizedSources?}` | `serverTime, deviceId, pollIntervalSec, jobs`。`jobs` 返回本设备的任务。省略 `authorizedSources` 时保留原授权，传入列表时更新目录授权快照，空列表清空快照。每个授权目录含 `sourceId, displayName, displayPath, available, revoked, updatedAt` |
| GET `/api/companion/jobs` | 无 | `deviceId, jobs[]`，只包含本设备所属任务 |
| GET `/api/jobs/session` | 查询 `jobId` | `session` 为 null 或可续传会话，含 `sessionId, jobId, baseGeneration, mode, runId, commitStarted, uploadPaths, uploadedOffsets, targetManifest, totalBytes, createdAt`。偏移单位为字节 |
| POST `/api/jobs/plan` | `{jobId, files, mode?, runId?}`；每项为 `{relPath, size, sha256}`，大小为非负字节数，摘要为 SHA-256 十六进制。每批最多 10,000 项，JSON 请求体上限 10 MiB | `sessionId, mode, runId, uploadPaths, unchangedPaths, deletedPaths, totalUploadBytes, job` |
| POST `/api/jobs/chunk` | `{jobId, sessionId, relPath, offset, dataBase64, chunkSha256?, fileSha256?}`；`offset` 为字节偏移，当前 Windows 伴侣默认读取 4 MiB 分片，单片解码后服务端最多接受 8 MiB | `relPath, nextOffset, idempotentReplay, job`。已接收且内容一致的重复片段可返回现有偏移。发生偏移冲突时重新查询会话 |
| POST `/api/jobs/commit` | `{jobId, sessionId, excludeRelPaths?}`，可选数组列出本次跳过的相对路径 | 校验清单、已上传长度与摘要，提交到 NAS 目标目录后返回 `manifestGeneration, job`；重复提交已完成会话可返回 `idempotentReplay: true` |
| POST `/api/companion/job-state` | `{jobId, phase, localPaused?, percent?, transferredBytesText?, lastSyncAt?, commandAck?, reportSummary?, runId?}` | `job`；`commandAck` 用 `id, status` 回应之前的命令。上报完成不能代替服务器提交 |

`plan.mode` 默认为 `full`，按完整清单计算增、改、缺失项，已有备份中确认删除的项在 NAS 端按 `.del` 归档规则保留。当前 Windows 伴侣显式使用 `batch`，默认每批最多 1,000 个文件，只处理本批文件，未列出的文件不进入删除计划。伴侣断线后以服务端会话和偏移恢复，任务报告用 `runId` 关联本轮。常见阶段包括 `scanning, hashing, planning, transferring, retrying, resuming, confirming, completed, completed_with_warnings, paused, failed`，等待执行时为 `queued`。命令回执的 `status` 支持 `acknowledged / running / completed / rejected`，更新已有命令时须匹配其 ID。

## 错误与验证

| 错误码 | 客户端处理 |
| --- | --- |
| `INVALID_PAIRING_CODE / PAIRING_CODE_USED / PAIRING_CODE_EXPIRED`、`LAN_TLS_CERT_UNAVAILABLE` | 检查 NAS HTTPS 入口并重新生成配对串。429 `PAIRING_RATE_LIMITED / COMPANION_RATE_LIMITED` 按 `retryAfterSec` 等待 |
| `INVALID_COMPANION_TOKEN / DEVICE_REVOKED / DEVICE_JOB_FORBIDDEN` | 核对配对设备、任务归属和授权；设备撤销后需重新配对 |
| `SOURCE_NOT_AUTHORIZED / TARGET_PATH_CONFLICT / DATA_POOL_NOT_READY` | 复核伴侣源目录授权、NAS 目标目录是否与其他任务重叠，以及数据池实际挂载状态 |
| `OFFSET_MISMATCH / SESSION_NOT_FOUND / STALE_BACKUP_SESSION / INCOMPLETE_UPLOAD / CHUNK_CHECKSUM_MISMATCH / CHECKSUM_MISMATCH / COMMIT_REQUIRED` | 查询当前任务、会话与偏移，按需重新制定计划或重传缺失的数据，再提交并确认结果 |

NAS 路由与传输由 [xmhub_pcbackup/http_server.py](../adapters/pcbackup/runtime/xmhub_pcbackup/http_server.py) 实现，客户端 TLS 固定与 HTTP 逻辑见 [tls_client.py](../companion/pcbackup/tls_client.py)；配对操作与便携包验签见[伴侣指南](PCBACKUP_COMPANION.md)，断点续传与 Windows/SMB 实测范围见[验收基线](VALIDATION.md#rp05-实机覆盖与边界)。
