# 115 网盘同步插件 API

`115sync` 在 NAS 用户数据目录与 115 网盘之间执行单向上传或下载。每个任务选择一个云目录、一个 NAS 目录和一个方向。请求表、状态字段、调度及退出清理见[云盘同步工作台共用 API](CLOUDSYNC_API_CONTRACT.md)。

## 工作台入口

从工作台 HTML 读取 `plugin-base-path`、`session-token`、`csrf-token`。LAN 的前缀是 Hub 入口下的 `/apps/115sync`，小米客户端的市场前缀为 `/plugin/<uid>/pluginhub/apps/115sync`，固定入口为 `/plugin/<uid>/xmhub115sync`。业务请求使用 `X-115sync-Session` 或 `xiaomi_115sync_session` Cookie，POST 还需 `X-CSRF-Token`。

| 用户操作 | 接口 | 115 侧行为 |
| --- | --- | --- |
| 首次配置 | GET `/api/status`；POST `/api/appid/verify`，提交 `{appId}` | 通过 115 开放平台的设备授权接口校验 App ID，成功即返回待扫描二维码及状态快照 |
| 扫码与重连 | POST `/api/auth/qr/start`、`/api/auth/qr/poll`、`/api/auth/health-check`，各传 `{}` | 扫描后由 NAS 核对 115 授权状态、换取授权并读取账号资料。只有 `pollStatus:"authorized"` 表示绑定完成 |
| 核实绑定、退出或解绑 | GET `/api/auth/reconcile`；POST `/api/auth/logout` 或 `/api/auth/unbind` | 退出请求携带当前 `expectedAccountId, expectedSessionEpoch`。可选择保留任务断点，或清理此账号的受管临时数据 |
| 选择 NAS 目录 | GET `/api/directories`；POST `/api/directories/mkdir` | 通过当前机主的数据目录选择本地上传源或下载目标；云端目录由 `cloudPath` 指定 |
| 创建与跟踪同步 | POST 与 GET `/api/tasks`；POST `/api/tasks/action` | 创建与操作需校验账号、代次。任务列表仅含当前 115 账号的任务 |

## 115 的返回值与传输

- `providerId` 固定为 `115sync`。`activeAccount.accountId` 取 115 稳定用户标识，账号名和容量来自用户资料。`quotaUsedText`、`quotaTotalText` 优先取 115 返回的已格式化容量，缺失时分别回退为“已授权”和“云端配额已连接”。
- 展示后端返回的 `qrUrl`。普通链接可在工作台本地生成二维码，`data:image/` 内容可直接作为二维码图片。无需由前端接触 115 的授权交换参数。
- 上传按 `cloudPath` 定位或建立 115 目录。后端计算文件 SHA-1 和前 128 KiB 摘要，由 115 判定能否秒传；其余文件使用 115 签发的 OSS 上传信息，支持分片续传以及完成确认。已有上传记录会与实际云端目录条目再次核对。
- 下载递归枚举指定 115 目录，通过供应商取得文件下载地址，使用临时文件保存进度，按大小及可用的 SHA-1 校验后发布到 NAS 目标。完成状态以任务的 `serverConfirmedCompleted` 为准。

## 部署与验证

运行单元为 `xiaomi-115-sync.service`，程序入口在 `/data/plugin/115-sync/current`，默认状态目录为 `/data/backup/plugins/115sync/state`。正式业务通过本机 Unix socket 提供，`127.0.0.1:18115` 为探活端口。此端口上的 `GET /healthz` 和 `GET /api/status` 仅返回 `ok, service`；账号、二维码和任务状态通过已认证的工作台查询。[插件配置](../adapters/115sync/spec.json) · [服务单元](../adapters/115sync/xiaomi-115-sync.service)

RP05 已记录状态展示与非法 App ID 拦截。115 真账号的扫码、上传、下载及断点恢复仍待现场验收。供应商协议适配由本地模拟服务覆盖。[验证范围](VALIDATION.md) · [云盘接口测试](../tests/test_cloudsync_backend.py)
