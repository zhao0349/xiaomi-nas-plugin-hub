# Motrix 下载工作台 API

Motrix 工作台接收公开 HTTP(S) 文件直链和 BT 磁力链，通过 NAS 上的 Motrix Server 建立下载任务。工作台维护自己的队列，展示引擎报告的传输进度，并在机主数据目录上核验完成结果。

## 入口与会话

从社区市场打开 Motrix，或从已固定的客户端入口进入。LAN 工作台位于当前 Hub 的 `/apps/motrix` 下。在工作台 HTML 读取 `plugin-base-path`、`session-token` 和 `csrf-token`，相对该前缀请求 API。请求使用 `X-Motrix-Session` 或 `xiaomi_motrix_session` Cookie，POST 同时发送 `X-CSRF-Token`。

例如，先用 `GET /api/directories` 选择 `savePath`，再将 `{sourceUri, savePath}` 提交到 `POST /api/tasks`。响应中的 `task.id` 形如 `mx-task-<12位十六进制>`。用 `GET /api/tasks?filter=downloading` 读取活动任务，或对该 ID 调用 `POST /api/tasks/action` 暂停、恢复、核验或删除。Motrix 初始下载、上传限速分别为 120、30 MiB/s，可用 `POST /api/limits` 调整。完整请求字段、操作响应和错误处理见[下载工作台公共 API](DOWNLOAD_API_COMMON.md)。

## 链接如何进入引擎

| 输入与动作 | Motrix 行为 |
| --- | --- |
| HTTP(S) 直链 | 驱动构造 `type:"http"` 任务，向 `command:createTask` 传递 URL、容器内目录及从链接推断的文件名。 |
| `magnet:?` 磁力链 | 构造 `type:"bt", payload.kind:"magnet"` 任务。工作台没有供调用方指定分片或文件索引的字段。 |
| 引擎接单 | Motrix 返回 `created`、`reused` 或 `rechecked` 且给出 `taskId`，服务据此关联工作台记录。分别用 `command:pauseTask`、`command:resumeTask` 控制传输。移除时对引擎使用 `deleteWithFiles:false`，按工作台请求在 NAS 侧决定能安全清理的文件。 |
| 进度与终态 | 从 `query:getTaskDetail` 取状态、总量、收取字节和速率，从 `query:getTaskFiles` 取选中的文件；直链还可使用详情给出的最终文件路径。引擎须报告 `completed`、过渡阶段为 `idle`、有效总量为正且数据和选中文件完整，之后由 NAS 核对实际文件。成功以 `serverConfirmedCompleted=true` 为准。 |

## 受管资源与生命周期

| 资源 | 默认值及行为 |
| --- | --- |
| 插件服务 | `motrix-web-proxy.service` 运行 `/data/plugin/motrix/current` 的工作台。正式控制请求走 `/run/xiaomi-motrix/http.sock`，`127.0.0.1:18123` 用于探活。 |
| 下载引擎 | 容器 `xiaomi-hub-motrix`，默认镜像 `ghcr.io/agalwood/motrix-server:2.0.0-beta.40`；`recommendedImages` 也列出该仓库的 `latest`。控制端口映射为 `127.0.0.1:8080:8080`。驱动在后端读取私有 operator token，通过 Motrix Server 的 operator HTTP RPC 工作。 |
| 资源与目录 | 容器内存限额 384 MiB，PID 限额 192，根文件系统只读，`/tmp` 为 64 MiB tmpfs。容器以机主数据目录 UID/GID 运行。机主数据根映射至 `/downloads`，`/data/plugin/motrix/engine-config` 映射至 `/data`。工作台自己的状态在 `/data/backup/plugins/motrix/state`。 |

从引擎面板部署时，`POST /api/engine/deploy` 可返回 202，用 `/api/engine/operations?id=…` 查看终态，再读取 `/api/engine/status`。启动、停止与卸载均检查本插件的容器所有权。卸载引擎会保留下载数据和引擎配置；“删除任务并清理文件”是对所选任务单独操作。NAT 是宿主机的共享设置，两款下载插件均可读取，改变开关需要二次确认。

## 已验证范围

RP05 固件 `1.0.10.499` 的既有验收使用已部署的受管引擎，从工作台 API 提交 HTTPS 直链。服务确认完成，65,536 字节文件与源数据逐字节一致；新目录权限为 `0770`、文件为 `0644`，UID/GID 与机主匹配，机主 Unix 身份能删除文件。这项记录覆盖 HTTPS 路径。磁力链适配、RPC 拒绝、断线和清理分支另有本地测试；通过小米客户端删除文件仍待单独验证。[实机记录](VALIDATION.md) · [下载后端测试](../tests/test_download_backend.py) · [服务定义](../adapters/motrix/motrix-web-proxy.service)
