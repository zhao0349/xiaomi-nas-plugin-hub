# Motrix 下载工作台 API

Motrix 工作台接收公开 HTTP(S) 文件直链与 BT 磁力链，通过 NAS 上的受管 Motrix Server 发起下载任务，并由工作台维护独立队列、展示实时传输进度及在机主数据目录中核验落盘文件。

## 入口与会话

可从社区市场或已固定的客户端入口打开 Motrix，局域网工作台则位于 Hub 前缀下的 `/apps/motrix`。前端从工作台 HTML 读取 `plugin-base-path`、`session-token` 和 `csrf-token` 并相对该前缀发起 API 请求——请求携带 `X-Motrix-Session` 或 `xiaomi_motrix_session` Cookie，`POST` 同时附加 `X-CSRF-Token`。

常规流程为先通过 `GET /api/directories` 选定 `savePath`，再向 `POST /api/tasks` 提交 `{sourceUri, savePath}`（返回中的 `task.id` 形如 `mx-task-<12 位十六进制>`），之后便可调用 `GET /api/tasks?filter=downloading` 轮询进度，或针对该 ID 调用 `POST /api/tasks/action` 执行暂停、恢复、完成核验或删除；Motrix 默认全局限速为下载 `120 MiB/s`、上传 `30 MiB/s`，可通过 `POST /api/limits` 调整。完整请求字段、操作响应与错误码参见[下载工作台公共 API](DOWNLOAD_API_COMMON.md)。

## 链接如何进入引擎

| 输入与动作 | Motrix 行为 |
| --- | --- |
| HTTP(S) 直链 | 驱动构造 `type:"http"` 任务，向 `command:createTask` 传递 URL、容器内目录及从链接推断的文件名。 |
| `magnet:?` 磁力链 | 构造 `type:"bt", payload.kind:"magnet"` 任务。工作台没有供调用方指定分片或文件索引的字段。 |
| 引擎接单 | Motrix 返回 `created`、`reused` 或 `rechecked` 且给出 `taskId`，服务据此关联工作台记录。磁力链解析出元数据并自动分裂出后续 BT 下载任务时，服务会通过 `query:listTasks` 与 `infoHash` 自动接续关联新任务句柄并清理旧句柄；分别用 `command:pauseTask`、`command:resumeTask` 控制传输。移除时向引擎全部关联句柄下发 `deleteWithFiles:false` 并保留短时残余任务守望，按工作台请求在 NAS 侧决定能安全清理的文件，包括 `.motrix`、`.motrix.aria2`、`.aria2`、`<infoHash>.torrent` 及归属当前任务的临时子目录，同时保留原有文件。若引擎内存在未在当前工作台登记的历史残留任务，`GET /api/status` 会在 `orphanTasks` 返回摘要，工作台仅在检测到残留时展示一键清除按钮（默认隐藏），通过 `POST /api/tasks/orphans/clear` 移除全部未登记句柄并在确保安全时清理对应的 `.motrix` 与 `.aria2` 临时文件。 |
| 进度与终态 | 从 `query:getTaskDetail` 取状态、总量、收取字节和速率，从 `query:getTaskFiles` 取选中的文件；直链还可使用详情给出的最终文件路径。引擎须报告 `completed`、过渡阶段为 `idle`、有效总量为正且数据和选中文件完整，之后由 NAS 核对实际文件。成功以 `serverConfirmedCompleted=true` 为准。 |

## 受管资源与生命周期

| 资源 | 默认值及行为 |
| --- | --- |
| 插件服务 | `motrix-web-proxy.service` 运行 `/data/plugin/motrix/current` 的工作台。正式控制请求走 `/run/xiaomi-motrix/http.sock`，`127.0.0.1:18123` 用于探活。 |
| 下载引擎 | 容器 `xiaomi-hub-motrix`，默认镜像 `ghcr.io/agalwood/motrix-server:2.0.0-beta.40`；`recommendedImages` 也列出该仓库的 `latest`。控制端口映射为 `127.0.0.1:8080:8080`。驱动在后端读取私有 operator token，通过 Motrix Server 的 operator HTTP RPC 工作。 |
| 资源与目录 | 容器内存限额 384 MiB，PID 限额 192，根文件系统只读，`/tmp` 为 64 MiB tmpfs。容器以机主数据目录 UID/GID 运行。机主数据根映射至 `/downloads`，`/data/plugin/motrix/engine-config` 映射至 `/data`。工作台自己的状态在 `/data/backup/plugins/motrix/state`。 |
| 闲置减写盘 | 后端部署受管容器时会保留现有密钥与偏好字段，并将 `settings.json` 中的 `engine.sessionSaveInterval` 设为 `3600` 秒（`motrix-server` 配置校验上限为 `10–3600`，任务状态切换及停机时仍立即保存），降低空载期 eMMC 刷盘频率；由于上游 `motrix-server` 启动校验要求 `MOTRIX_DEFAULT_SAVE_DIR` 可写且位于允许根路径内，容器默认下载目录保持 `/downloads`。 |

从引擎面板部署时，`POST /api/engine/deploy` 可返回 202，用 `/api/engine/operations?id=…` 查看终态，再读取 `/api/engine/status`。启动、停止与卸载均检查本插件的容器所有权。卸载引擎会保留下载数据和引擎配置；“删除任务并清理文件”是对所选任务单独操作。NAT 是宿主机的共享设置，两款下载插件均可读取，改变开关需要二次确认。

服务单元定义见 [motrix-web-proxy.service](../adapters/motrix/motrix-web-proxy.service)。HTTPS 直链下载与文件权限的实机覆盖见[验收基线](VALIDATION.md#rp05-实机覆盖与边界)，磁力链适配与 RPC 异常路径测试见[驱动与校验测试](../tests/test_download_validation_and_drivers.py)。
