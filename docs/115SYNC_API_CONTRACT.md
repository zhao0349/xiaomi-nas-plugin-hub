# 115 网盘同步插件 API

`115sync` 负责在 NAS 用户数据目录与 115 网盘之间执行单向上传或下载，每条任务需指定一个云端目录、一个 NAS 本地目录以及传输方向；完整的公共路由、状态字段、定时调度与退出清理规则见[云盘同步工作台共用 API](CLOUDSYNC_API_CONTRACT.md)。

## 工作台入口

前端从工作台 HTML 读取 `plugin-base-path`、`session-token` 和 `csrf-token`：局域网入口的前缀为 Hub 下的 `/apps/115sync`，小米客户端市场入口为 `/plugin/<uid>/pluginhub/apps/115sync`，固定快捷入口为 `/plugin/<uid>/xmhub115sync`。业务请求统一使用 `X-115sync-Session` 或 `xiaomi_115sync_session` Cookie，`POST` 请求同时需要附带 `X-CSRF-Token`。

| 用户操作 | 接口 | 115 侧行为 |
| --- | --- | --- |
| 首次配置 | GET `/api/status`；POST `/api/appid/verify`，提交 `{appId}` | 通过 115 开放平台的设备授权接口校验 App ID，成功即返回待扫描二维码及状态快照 |
| 扫码与重连 | POST `/api/auth/qr/start`、`/api/auth/qr/poll`、`/api/auth/health-check`，各传 `{}` | 扫描后由 NAS 核对 115 授权状态、换取授权并读取账号资料。只有 `pollStatus:"authorized"` 表示绑定完成 |
| 核实绑定、退出或解绑 | GET `/api/auth/reconcile`；POST `/api/auth/logout` 或 `/api/auth/unbind` | 退出请求携带当前 `expectedAccountId, expectedSessionEpoch`。可选择保留任务断点，或清理此账号的受管临时数据 |
| 选择 NAS 目录 | GET `/api/directories`；POST `/api/directories/mkdir` | 通过当前机主的数据目录选择本地上传源或下载目标；云端目录由 `cloudPath` 指定 |
| 创建与跟踪同步 | POST 与 GET `/api/tasks`；POST `/api/tasks/action` | 创建与操作需校验账号、代次。任务列表仅含当前 115 账号的任务 |

## 115 的返回值与传输

- `providerId` 固定为 `115sync`，`activeAccount.accountId` 取自 115 的稳定用户标识，账号名与容量均读取自用户资料；其中 `quotaUsedText` 与 `quotaTotalText` 优先使用 115 返回的已格式化容量文本，缺失时分别回退展示为「已授权」和「云端配额已连接」。
- 前端直接展示后端返回的 `qrUrl`：普通链接由工作台在本地生成二维码，若返回 `data:image/` 内容则直接作为图片渲染，前端无需接触 115 的任何授权交换参数。
- 上传时会按 `cloudPath` 定位或创建 115 目录，先由后端计算文件 SHA-1 及前 128 KiB 摘要提交 115 判定能否秒传，非秒传文件则使用 115 签发的 OSS 凭据执行分片断点续传与完成确认，并核对已有上传记录与实际云端目录条目。
- 下载时会递归枚举指定的 115 目录并通过供应商接口获取文件直链，先写入临时文件保存断点，经大小与可用 SHA-1 校验无误后再发布到 NAS 目标目录（任务终态以 `serverConfirmedCompleted` 为准）。

## 部署

服务单元为 `xiaomi-115-sync.service`，程序入口位于 `/data/plugin/115-sync/current`，默认状态目录位于 `/data/backup/plugins/115sync/state`。正式业务流量统一经本机 Unix socket 提供，`127.0.0.1:18115` 仅作探活端口（该端口上的 `GET /healthz` 与 `GET /api/status` 只返回 `ok, service`，账号、二维码和任务详情均须经已认证工作台查询）。[插件配置](../adapters/115sync/spec.json) · [服务单元](../adapters/115sync/xiaomi-115-sync.service)
