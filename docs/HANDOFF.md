# HANDOFF.md — 当前开发交接快照

> **维护约定**：本文档仅描述当前有效状态，按下方 5 个固定章节原地更新。任务完成后须移除过时待办，状态变化后须替换旧结论，禁止在文末追加更新日志、历史阶段记录或重复维护全仓文档导航。完整历史请查阅 Git 提交、PR 与 Issue。

## 1. 当前基线与状态

- **当前工作**：Docker 控制台已提供卷和网络的读写 API，第四个工作台标签页待 Part 2 接入。接口见下方交接表，宿主管理边界见[插件安全规范](../adapters/dockerctl/SECURITY.md)。
- **PC 备份**：NAS 目标初始留空，机主从目录浏览器选择。Linux 发行验收从签名安装并修复后的 Hub 登录，创建两个独立目标，独立伴侣同步，核对文件内容和刷新后的状态，再默认卸载并核对用户文件。Windows 便携包以 CI 临时密钥验签并独立运行；正式分发与 Windows 桌面人工验收仍待完成。
- **下载与同步**：下载任务返回 `status="error"`、`category="stopped"`，由 `errorMessage` 和 `etaText` 给出失败原因；重试和删除沿用原动作。115 和阿里云盘的本地源目录错误提示已指向恢复原目录、恢复权限或重建任务。
- **实机证据**：PR #32 的局部结果及适用条件见[验证基线](VALIDATION.md)。当前阶段的发行验证使用本地 Linux、模拟数据池及独立 Windows CI；RP05、官方小米客户端和外部账号仍待对应环境验收。

## 2. 正在推进的任务

- [ ] Part 2 前端接入 Docker 卷和网络，删除前展示影响并明确确认；WebDAV 编辑时向 `POST /api/connections` 传原连接 `id`，保持依赖该连接的任务；下载工作台展示 `errorMessage`，核对真实支持的输入协议和进度刷新。WebDAV 本地 5006 开关仅保存偏好。

- [ ] 在获得机主明确授权后，于 RP05 真机部署新版本并执行 L6 联合验收（含小米桌面/手机端、Docker/下载后台进度恢复、PC 备份真机配对与 Windows 10/11 桌面托盘/SmartScreen 实测），同时采集数据池权限/SMB 兼容性实测证据以评估 P1-C。
- [ ] **伴侣端正式签名发布通道**：由机主离线持有长期 ECDSA P-256 发行私钥（不使用 CI 临时测试密钥），通过正式 GitHub Release 发布签名便携包，将长期公钥 SHA-256 指纹固化至发行说明及 `verify_pcbackup_companion.py --public-key-sha256` 检查，并向 NAS `<plugin data>/companion/companion-release.json`（可通过 `--companion-release-manifest` / `COMPANION_RELEASE_MANIFEST` 指定）投递已签名发行清单。

### Part 2 前端接口

以下为各插件工作台下的相对路径。Docker 接口使用插件会话，POST 发送 JSON 并带 `X-CSRF-Token`。成功返回 HTTP 200，失败体为 `{ok:false,errorCode:string,error:string}`。

| Docker 路径 | 请求体 | 成功响应字段 |
| --- | --- | --- |
| `GET /api/volumes` | 无 | `{ok:true,volumes:Volume[]}` |
| `POST /api/volumes/create` | `{name:string}` | `{ok:true,volume:Volume,volumes:Volume[]}` |
| `POST /api/volumes/remove` | `{name:string}` | `{ok:true,removed:string,volumes:Volume[]}` |
| `GET /api/networks` | 无 | `{ok:true,networks:Network[]}` |
| `POST /api/networks/create` | `{name:string,driver?:"bridge",subnet?:string,gateway?:string,internal?:boolean}` | `{ok:true,network:Network,networks:Network[]}` |
| `POST /api/networks/remove` | `{id:string}` 或 `{name:string}`，只选一个 | `{ok:true,removed:string,networks:Network[]}` |

`GET /api/overview` 同时返回这两个数组。写操作返回更新后的完整数组；`removed` 原样返回请求中的名称或 ID。卷和网络名称匹配 `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`。新网络默认 `driver="bridge"`、`internal=false`。指定子网时传 IPv4 CIDR 网络地址，指定网关时须同时传入包含该 IPv4 地址的子网。删除网络优先传清单返回的 64 位十六进制 ID。

- `Volume` 的字符串字段为 `name, driver, mountpoint, scope, createdAt, protectedReason`，另有 `labels:Record<string,string>`、`containers:string[]`、`inUse:boolean`、`protected:boolean`。
- `Network` 的字符串字段为 `id, name, driver, scope, subnet, gateway, protectedReason`，另有 `containers:string[]`、`internal:boolean`、`inUse:boolean`、`protected:boolean`。
- 删除前先看 `protectedReason`，再展示 `containers`，其中包含已停止容器。原厂 `miot_central` 使用的卷或网络以及系统网络受保护。系统网络包含 `bridge, host, none, docker_gwbridge, miot_internal` 及 Docker 标记为 ingress 的网络。

| HTTP | `errorCode` 与界面处理 |
| --- | --- |
| 400 | 名称、目标、驱动和地址校验为 `INVALID_VOLUME_NAME`、`INVALID_NETWORK_NAME`、`INVALID_NETWORK_TARGET`、`INVALID_NETWORK_ID`、`UNSUPPORTED_NETWORK_DRIVER`、`INVALID_NETWORK_SUBNET`、`INVALID_NETWORK_GATEWAY`。字段类型或多传字段为 `INVALID_FIELD_TYPE`、`UNEXPECTED_FIELDS`。共用请求解析还可返回 `INVALID_CONTENT_LENGTH`、`PAYLOAD_OUT_OF_BOUNDS`、`INCOMPLETE_REQUEST_BODY`、`INVALID_JSON`、`INVALID_JSON_SCHEMA`。其他 Docker CLI 拒绝可返回 `DOCKER_COMMAND_FAILED`，读取容器清单的通用回退码为 `DAEMON_UNAVAILABLE`。 |
| 403 | `PROTECTED_VOLUME`、`PROTECTED_NETWORK` 展示保护原因。共用拒绝码有 `MOUNT_PERMISSION_DENIED`、`INVALID_CSRF_TOKEN`、`CROSS_ORIGIN_DENIED`、`IDENTITY_FORBIDDEN`、`HEALTH_PORT_ISOLATED`。 |
| 409 | 同名为 `VOLUME_ALREADY_EXISTS`、`NETWORK_ALREADY_EXISTS`；占用为 `VOLUME_IN_USE`、`NETWORK_IN_USE`，刷新清单展示容器；`AMBIGUOUS_NETWORK_NAME` 改用完整 ID。Docker 通用冲突码还包括 `CONTAINER_IN_USE`、`PORT_CONFLICT`。 |

未登录返回 401 `UNAUTHORIZED`。资源已消失返回 404 `VOLUME_NOT_FOUND` 或 `NETWORK_NOT_FOUND`，可刷新清单。清单格式不完整可返回 502 `INVALID_DOCKER_INVENTORY`；守护进程无法连接返回 503 `DAEMON_UNAVAILABLE`。

下载器的公开任务在引擎报错时返回 `status="error"`、`category="stopped"`、`downloadSpeedText="0 B/s"`，`errorMessage` 与 `etaText` 同为“下载引擎异常”或“文件缺失”。正常状态的 `errorMessage` 为空字符串。重试与删除分别向 `POST /api/tasks/action` 发送 `{taskId,action:"resume"}` 和 `{taskId,action:"delete"}`。

WebDAV 用 `POST /api/connections` 提交 `{id?,name,url,username,password}`。编辑带原 ID，响应为 `{ok:true,connection:{id,name,url,username,hasPassword}}`。同来源（协议、主机、有效端口）且同用户名时，留空保留原密码。跨来源时，只要原连接有密码或本次用户名非空，就须重输密码；同来源改用户名且原连接有密码时也须重输。应填而留空返回 400 `CREDENTIALS_REENTRY_REQUIRED`，原 ID 不存在返回 404 `CONNECTION_NOT_FOUND`。

## 3. 下一步行动

1. Part 2 按 Docker 专项 API 接入工作台。WebDAV 编辑复用同源同用户留空保留密码的契约，有已保存凭据时更换来源或账号需重输；下载工作台继续将停止分类的任务映射至 `resume` 操作。
2. 在机主授权后按 [`docs/DEPLOYMENT.md`](DEPLOYMENT.md) 部署至 RP05 实机，逐项验收：信任锚与 `repair`、原生入口投影、诊断导出、桌面/手机客户端交互、`FolderBrowserModal`、`dockerctl` 宿主模式及 `pcbackup` 真机 TLS `:18443` 配对与大文件断点恢复。
3. 补齐伴侣端正式签名发布通道（托管机主长期 P-256 私钥、正式 GitHub Release 分发、固化长期公钥指纹并接入 NAS `<plugin data>/companion/companion-release.json`）。
4. 依据 RP05 实机数据池属主与 SMB 兼容证据评估 P1-C，后续按 [`docs/ROADMAP.md`](ROADMAP.md) 推进 P3 正式发行与文档/合规收尾。

## 4. 阻塞及未验证事项

- **当前阻断**：暂无。
- **待实机验证**：RP05 真机 `scripts/deploy.sh` 一键部署/修复/诊断；小米桌面客户端（`desktop_micro_app`）与手机客户端（`mobile_app_webview`）实机行为；P1-C 数据池降权与 SMB 兼容实测；真实 115/阿里云盘与外部 WebDAV 服务端链路；RP05 真机 `:18443` 下 PC 备份伴侣传输恢复与 Windows 10/11 桌面交互、开机自启与 SmartScreen 实测。

## 5. 关键证据与当前任务入口

> 仅记录与当前在途任务直接相关的临时入口或关键证据；任务结束后清除，不维护全仓常驻索引（全仓导航见 `README.md`）。

- PC 备份 Windows 伴侣专项设计与验收标准：[`docs/PCBACKUP_COMPANION.md`](PCBACKUP_COMPANION.md)
- 当前阶段路线与验收标准：[`docs/ROADMAP.md`](ROADMAP.md)
- 部署、信任锚与诊断操作手册：[`docs/DEPLOYMENT.md`](DEPLOYMENT.md)
- 全仓安全共识与诊断/信任边界：[`docs/SECURITY_ARCHITECTURE.md`](SECURITY_ARCHITECTURE.md)
- 硬件实机约束沉淀目标：[`docs/RUNTIME_CONSTRAINTS.md`](RUNTIME_CONSTRAINTS.md)
