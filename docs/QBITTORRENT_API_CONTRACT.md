# qBittorrent 下载工作台 API

qBittorrent 工作台接收 BT 磁力链和公开 HTTP(S) 种子文件链接。HTTP(S) 地址交给 qBittorrent 获取种子元数据，文件名无需以 `.torrent` 结尾；下载任意普通文件直链可使用 [Motrix](MOTRIX_API_CONTRACT.md)。

## 入口与会话

从社区市场打开 qBittorrent，或从已固定的客户端入口进入。LAN 工作台位于当前 Hub 的 `/apps/qbittorrent` 下。读取工作台 HTML 中的 `plugin-base-path`、`session-token` 和 `csrf-token`，相对于工作台前缀请求 API。请求使用 `X-Qbittorrent-Session` 或 `xiaomi_qbittorrent_session` Cookie，POST 同时发送 `X-CSRF-Token`。

例如，使用 `GET /api/directories` 选择 `savePath`，向 `POST /api/tasks` 提交 `{sourceUri, savePath}`；得到 `task.id`，形如 `qb-task-<12位十六进制>`。后续暂停、恢复、校验和删除一律向 `POST /api/tasks/action` 传该 ID。用 `GET /api/tasks?filter=stopped` 查暂停与错误任务，以 `errorMessage` 区分异常。初始下载、上传限速分别为 80、20 MiB/s，可用 `POST /api/limits` 调整。完整路由、字段和错误处理见[下载工作台公共 API](DOWNLOAD_API_COMMON.md)。

## 链接、任务关联与核验

| 操作 | qBittorrent 行为 |
| --- | --- |
| 提交磁力链 | 驱动向 Web API v2 的 `torrents/add` 提交链接、保存目录、文件名和关联标签。合法 BTIH 可直接关联引擎任务，相同种子重复提交返回 `DUPLICATE_DOWNLOAD_TASK`。 |
| 提交远程种子文件 | 引擎接单后，服务用本次提交的唯一标签查询实际种子哈希。元数据尚未到达时保留关联，外部调用方持续使用原工作台任务 ID；此时部分控制动作可返回 `ENGINE_TASK_PENDING`。删除操作可返回 `deferredEngineCancel:true`，由后台在关联解析后继续取消。 |
| 暂停、恢复、限速 | 驱动优先使用 v2 的 `torrents/stop` 和 `torrents/start`，在接口返回 404 时兼容 `pause` 和 `resume`。全局下载和上传限速交给引擎，以 B/s 应用。 |
| 完成与删除 | 驱动读取种子状态和文件列表，跳过优先级为 0 的未选文件。引擎状态正常、进度达到 100%、剩余字节为 0、有效总量为正且选中文件都完成，才进入 NAS 文件核验。以 `serverConfirmedCompleted=true` 为最终结果。删除时向引擎要求保留文件；工作台依据 `deleteWithFiles` 及本地清单决定实际清理范围。 |

## 受管资源与生命周期

| 资源 | 默认值及行为 |
| --- | --- |
| 插件服务 | `xiaomi-qbittorrent.service` 运行 `/data/plugin/qbittorrent/current` 的工作台。正式控制请求走 `/run/xiaomi-qbittorrent/http.sock`，`127.0.0.1:18122` 用于探活。 |
| 下载引擎 | 容器 `xiaomi-hub-qbittorrent`，默认镜像 `lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474`，`recommendedImages` 也列出该仓库的 `latest`。Web API 映射为 `127.0.0.1:18088:18088`。后端管理 WebUI 凭据和上游登录会话，客户端仅持有工作台会话。 |
| 资源与目录 | 容器内存限额 512 MiB、PID 限额 256，根文件系统可写。用机主 UID/GID 配置 LinuxServer 镜像的 `PUID, PGID`，`UMASK=007`。机主数据根映射至 `/nas-data`，`/data/plugin/qbittorrent/engine-config` 映射至 `/config`。工作台状态与私有 WebUI 凭据在 `/data/backup/plugins/qbittorrent/state`。 |

从受管引擎面板部署、启动、停止或卸载。部署返回 202 时，使用操作 ID 查询 `/api/engine/operations?id=…`。部署冲突返回 429，存在进度记录时可接续跟踪 `activeOperation`。已有同名外部容器会阻止接管，移除受管容器会保留引擎配置和机主数据。网桥 NAT 变更需要单独确认。

## 已验证范围

RP05 固件 `1.0.10.499` 的既有验收在已部署的受管容器上，通过工作台 API 提交带 HTTPS Web Seed 的 BitTorrent 任务。后端确认完成，65,536 字节样本与源数据逐字节一致；目录为 `0770`、文件为 `0660`，UID/GID 与机主匹配，机主 Unix 身份能删除文件。延迟哈希关联、选择性下载、相同种子去重与上游拒绝由本地测试验证。小米客户端下载文件删除及不同公共 Tracker、DHT 网络条件需独立验证。[实机记录](VALIDATION.md) · [下载后端测试](../tests/test_download_backend.py) · [服务定义](../adapters/qbittorrent/xiaomi-qbittorrent.service)
