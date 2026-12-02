# 阿里云盘同步插件 API

`aliyundrivesync` 在 NAS 用户数据目录与当前阿里云盘账号的默认云盘之间执行单向同步。请求表、状态字段、调度及退出清理见[云盘同步工作台共用 API](CLOUDSYNC_API_CONTRACT.md)。

## 工作台入口

从工作台 HTML 读取 `plugin-base-path`、`session-token`、`csrf-token`。LAN 前缀是 Hub 入口下的 `/apps/aliyundrivesync`，小米客户端的市场前缀为 `/plugin/<uid>/pluginhub/apps/aliyundrivesync`，固定入口为 `/plugin/<uid>/xmhubaliyundrivesync`。业务请求使用 `X-Aliyundrivesync-Session` 或 `xiaomi_aliyundrivesync_session` Cookie，POST 还需 `X-CSRF-Token`。

| 用户操作 | 接口 | 阿里云盘侧行为 |
| --- | --- | --- |
| 首次配置 | GET `/api/status`；POST `/api/appid/verify`，提交 `{appId}` | 通过阿里云盘开放平台校验应用并创建扫码会话，申请账号基本信息、文件读和文件写权限 |
| 扫码与重连 | POST `/api/auth/qr/start`、`/api/auth/qr/poll`、`/api/auth/health-check`，各传 `{}` | NAS 查询当前二维码状态，确认后换取授权，再读取用户与默认云盘信息。过期时重新申请二维码 |
| 核实绑定、退出或解绑 | GET `/api/auth/reconcile`；POST `/api/auth/logout` 或 `/api/auth/unbind` | 退出请求携带当前 `expectedAccountId, expectedSessionEpoch`。清理失败时核实绑定，再决定是否继续清理 |
| 选择 NAS 目录 | GET `/api/directories`；POST `/api/directories/mkdir` | 返回 NAS 用户目录的逻辑路径；默认云盘中的目录通过 `cloudPath` 指定 |
| 创建与跟踪同步 | POST 与 GET `/api/tasks`；POST `/api/tasks/action` | 创建与操作需校验账号、代次。列表只显示当前阿里云盘账号的任务 |

## 阿里云盘的返回值与传输

- `providerId` 固定为 `aliyundrivesync`。`activeAccount.accountId` 是稳定用户 ID，`accountName` 取用户资料中的昵称或名称。当前适配器的 `quotaUsedText` 和 `quotaTotalText` 分别返回“已授权”和“云端配额已连接”。
- 普通 `qrUrl` 是针对当前扫码会话的阿里云盘授权页，前端用它在本地生成二维码。若供应商返回可直接显示的 `data:image/` 内容，则展示图片。接口在 `pollStatus:"authorized"` 后返回已绑定的账号和该账号的任务。
- 上传和下载均先查询账号的 `default_drive_id`。上传按路径定位或建立云目录，创建云文件时使用 `auto_rename` 处理重名；调用方应允许供应商分配新名称。后端支持秒传、分片上传及远端合并确认，并核对已记录文件与实际云端条目。
- 下载递归列举默认云盘下的目标目录，通过供应商签发的下载链接获取文件。后端支持按字节范围续传，在发布临时文件前核对大小和可用的 SHA-1。进度为 100 且状态为 `confirming` 时应继续等待后端确认。

## 部署与验证

运行单元为 `xiaomi-aliyundrive-sync.service`，程序入口在 `/data/plugin/aliyundrive-sync/current`，默认状态目录为 `/data/backup/plugins/aliyundrivesync/state`。正式业务通过本机 Unix socket 提供，`127.0.0.1:18117` 为探活端口。此端口上的 `GET /healthz` 和 `GET /api/status` 仅返回 `ok, service`；账号、二维码和任务状态通过已认证的工作台查询。[插件配置](../adapters/aliyundrivesync/spec.json) · [服务单元](../adapters/aliyundrivesync/xiaomi-aliyundrive-sync.service)

RP05 已记录状态展示与非法 App ID 拦截。阿里云盘真账号的扫码、上传、下载及断点恢复仍待现场验收。供应商协议适配由本地模拟服务覆盖。[验证范围](VALIDATION.md) · [云盘接口测试](../tests/test_cloudsync_backend.py)
