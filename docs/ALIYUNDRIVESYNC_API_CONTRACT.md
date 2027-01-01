# 阿里云盘同步插件 API

`aliyundrivesync` 负责在 NAS 用户数据目录与当前阿里云盘账号的默认云盘之间执行单向同步；完整的公共路由、状态字段、定时调度与退出清理规则见[云盘同步工作台共用 API](CLOUDSYNC_API_CONTRACT.md)。

## 工作台入口

前端从工作台 HTML 读取 `plugin-base-path`、`session-token` 和 `csrf-token`：局域网入口的前缀为 Hub 下的 `/apps/aliyundrivesync`，小米客户端市场入口为 `/plugin/<uid>/pluginhub/apps/aliyundrivesync`，固定快捷入口为 `/plugin/<uid>/xmhubaliyundrivesync`。业务请求统一使用 `X-Aliyundrivesync-Session` 或 `xiaomi_aliyundrivesync_session` Cookie，`POST` 请求同时需要附带 `X-CSRF-Token`。

| 用户操作 | 接口 | 阿里云盘侧行为 |
| --- | --- | --- |
| 首次配置 | GET `/api/status`；POST `/api/appid/verify`，提交 `{appId}` | 通过阿里云盘开放平台校验应用并创建扫码会话，申请账号基本信息、文件读和文件写权限 |
| 扫码与重连 | POST `/api/auth/qr/start`、`/api/auth/qr/poll`、`/api/auth/health-check`，各传 `{}` | NAS 查询当前二维码状态，确认后换取授权，再读取用户与默认云盘信息。过期时重新申请二维码 |
| 核实绑定、退出或解绑 | GET `/api/auth/reconcile`；POST `/api/auth/logout` 或 `/api/auth/unbind` | 退出请求携带当前 `expectedAccountId, expectedSessionEpoch`。清理失败时核实绑定，再决定是否继续清理 |
| 选择 NAS 目录 | GET `/api/directories`；POST `/api/directories/mkdir` | 返回 NAS 用户目录的逻辑路径；默认云盘中的目录通过 `cloudPath` 指定 |
| 创建与跟踪同步 | POST 与 GET `/api/tasks`；POST `/api/tasks/action` | 创建与操作需校验账号、代次。列表只显示当前阿里云盘账号的任务 |

## 阿里云盘的返回值与传输

- `providerId` 固定为 `aliyundrivesync`，`activeAccount.accountId` 为稳定用户 ID，`accountName` 取自用户资料中的昵称或名称；当前适配器的 `quotaUsedText` 与 `quotaTotalText` 分别固定返回「已授权」和「云端配额已连接」。
- 普通 `qrUrl` 对应当次扫码会话的阿里云盘授权页（由前端本地渲染二维码），若供应商返回 `data:image/` 则直接展示图片；扫码确认（`pollStatus: "authorized"`）后，接口即返回已绑定的账号与对应任务列表。
- 上传与下载前均会先查询账号的 `default_drive_id`：上传按路径定位或创建云端目录，并在新建文件时启用 `auto_rename` 应对重名（调用方应兼容供应商分配的新文件名），支持秒传、分片上传、远端合并确认以及已记录文件与实际云端条目的复核；
- 下载会递归列举默认云盘下的目标目录，通过供应商签发直链执行按字节范围续传，在经大小与可用 SHA-1 校验无误后才发布到最终目标（当进度显示 `100` 且状态为 `confirming` 时，前端应继续等待后端确认）。

### 上传回执与增量复核

按开放平台的[文件上传说明](https://www.yuque.com/aliyundrive/zpfszx/ezlzok)，`create` 创建分片会话时须核对云盘和父目录，示例中的 `status` 可为 `null`。秒传或复用已有文件时，若回执缺少云盘、父目录或状态，插件会按原文件 ID 查询详情。`complete` 缺少云盘 ID 时也要补查，但允许省略父目录和状态。确认回执中明确返回的空值或冲突值不能作为成功依据。

[文件详情](https://www.yuque.com/aliyundrive/zpfszx/gogo34oi2gy98w5d)和[文件列表](https://www.yuque.com/aliyundrive/zpfszx/zqkqp6)中的文件都须匹配目标云盘和父目录。两者均未承诺返回 `status`，若返回则须为 `available`。位置不明的列表项不能用于跳过上传。

## 部署

服务单元为 `xiaomi-aliyundrive-sync.service`，程序入口位于 `/data/plugin/aliyundrive-sync/current`，默认状态目录位于 `/data/backup/plugins/aliyundrivesync/state`。正式业务流量统一经本机 Unix socket 提供，`127.0.0.1:18117` 仅作探活端口（该端口上的 `GET /healthz` 与 `GET /api/status` 只返回 `ok, service`，账号、二维码和任务详情均须经已认证工作台查询）。[插件配置](../adapters/aliyundrivesync/spec.json) · [服务单元](../adapters/aliyundrivesync/xiaomi-aliyundrive-sync.service)
