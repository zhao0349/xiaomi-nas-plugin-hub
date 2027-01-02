# qBittorrent 下载工作台 API

qBittorrent 工作台支持 BT 磁力链与公开 HTTP(S) 种子文件链接（HTTP(S) 链接会直接交由 qBittorrent 拉取种子元数据，链接文件名无需以 `.torrent` 结尾）；若要下载普通文件直链，请使用 [Motrix](MOTRIX_API_CONTRACT.md)。

## 入口与会话

可从社区市场或已固定的客户端入口打开 qBittorrent，局域网工作台则位于 Hub 前缀下的 `/apps/qbittorrent`。前端从工作台 HTML 读取 `plugin-base-path`、`session-token` 和 `csrf-token` 并相对前缀发起请求——请求携带 `X-Qbittorrent-Session` 或 `xiaomi_qbittorrent_session` Cookie，`POST` 同时附加 `X-CSRF-Token`。

常规流程为先调用 `GET /api/directories` 选定 `savePath`，再向 `POST /api/tasks` 提交 `{sourceUri, savePath}`（返回中的 `task.id` 形如 `qb-task-<12 位十六进制>`），后续暂停、恢复、核验及删除一律针对该 ID 调用 `POST /api/tasks/action`；可通过 `GET /api/tasks?filter=stopped` 查看已暂停与出错任务并读取 `errorMessage`。qBittorrent 默认全局限速为下载 `80 MiB/s`、上传 `20 MiB/s`，可用 `POST /api/limits` 调整；完整路由、字段与错误码参见[下载工作台公共 API](DOWNLOAD_API_COMMON.md)。

## 链接、任务关联与核验

| 操作 | qBittorrent 行为 |
| --- | --- |
| 提交磁力链 | 驱动向 Web API v2 的 `torrents/add` 提交链接、保存目录、文件名和关联标签。引擎同步接单且含合法 BTIH 时直接关联任务，若 qBittorrent 5.2 返回异步待入队（`pending_count`），服务保留 `pending-tag:` 关联并在后续自动收敛，删除时通过 `cancelledPending` 在到单后继续取消；相同种子重复提交返回 `DUPLICATE_DOWNLOAD_TASK`。 |
| 提交远程种子文件 | 引擎接单后，服务用本次提交的唯一标签查询实际种子哈希。元数据尚未到达时保留关联，外部调用方持续使用原工作台任务 ID；此时部分控制动作可返回 `ENGINE_TASK_PENDING`。删除操作可返回 `deferredEngineCancel:true`，由后台在关联解析后继续取消。 |
| 暂停、恢复、限速 | 驱动优先使用 v2 的 `torrents/stop` 和 `torrents/start`，在接口返回 404 时兼容 `pause` 和 `resume`。全局下载和上传限速交给引擎，以 B/s 应用。 |
| 完成与删除 | 进度、总量和完成校验只计选中文件。优先级为 0 的路径只用于保护文件，不能作为临时文件清理；独立文件即使以 `.!qB` 结尾，也不能证明另一个空文件属于任务。引擎状态正常、进度达到 100%、剩余字节为 0、有效总量为正且选中文件都完成，才进入 NAS 文件核验。以 `serverConfirmedCompleted=true` 为最终结果。删除时向引擎要求保留文件；工作台依据 `deleteWithFiles` 及本地清单决定实际清理范围，未完成任务同时清理新建分片文件、`.!qB` 及 `.<infoHash>.parts`，保留原有文件。 |

## 受管资源与生命周期

| 资源 | 默认值及行为 |
| --- | --- |
| 插件服务 | `xiaomi-qbittorrent.service` 运行 `/data/plugin/qbittorrent/current` 的工作台。正式控制请求走 `/run/xiaomi-qbittorrent/http.sock`，`127.0.0.1:18122` 用于探活。 |
| 下载引擎 | 容器 `xiaomi-hub-qbittorrent`，默认镜像 `lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474`，`recommendedImages` 也列出该仓库的 `latest`。Web API 映射为 `127.0.0.1:18088:18088`。后端管理 WebUI 凭据和上游登录会话，客户端仅持有工作台会话。 |
| 资源与目录 | 容器内存限额 512 MiB、PID 限额 256，根文件系统可写，额外挂载只读空 `tmpfs`（`/var/empty-idle-save` 1 MiB）。用机主 UID/GID 配置 LinuxServer 镜像的 `PUID, PGID`，`UMASK=007`。机主数据根映射至 `/nas-data`，`/data/plugin/qbittorrent/engine-config` 映射至 `/config`。工作台状态与私有 WebUI 凭据在 `/data/backup/plugins/qbittorrent/state`。 |
| 闲置降唤醒 | 后端托管的 `qBittorrent.conf` 将全局默认路径（`Session\DefaultSavePath` 与 `Downloads\SavePath`）指向只读空 `/var/empty-idle-save`，并固定 `Session\SaveStatisticsInterval=0`，避免无下载任务时周期 `statfs()` 唤醒机械盘或刷写 eMMC（工作台下发每项任务仍显式携带 `/nas-data/...` 目标目录）。 |

从受管引擎面板部署、启动、停止或卸载。部署返回 202 时，使用操作 ID 查询 `/api/engine/operations?id=…`。部署冲突返回 429，存在进度记录时可接续跟踪 `activeOperation`。已有同名外部容器会阻止接管，移除受管容器会保留引擎配置和机主数据。网桥 NAT 变更需要单独确认。

服务单元定义见 [xiaomi-qbittorrent.service](../adapters/qbittorrent/xiaomi-qbittorrent.service)。带 HTTPS Web Seed 的 BitTorrent 任务与文件权限实测见[验收基线](VALIDATION.md#rp05-实机覆盖与边界)，种子去重与选择性下载测试见[取消与核验测试](../tests/test_download_cancel_and_verify.py)。
