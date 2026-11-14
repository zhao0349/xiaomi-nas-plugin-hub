# 存量后端与 M5c 第一方后端安全基线审计与收敛清单

对照 [全仓前后端分离与前端零信任安全架构规范](SECURITY_ARCHITECTURE.md) 的六大核心公理、八大工程纵深维度与 7 项 PR 必检门禁，本文档梳理全仓存量后端（`hub/*`、`adapters/devicemanager/*`、Nginx 反向代理模板）及 M5c 7 款第一方后端模块的安全审计差距与工程收敛措施。

---

## 1. 存量后端代码安全审计差距与收敛矩阵

| 审计编号 | 涉及模块 / 文件 | 对照规范章节 | 存量安全差距描述 | 收敛方案与工程落地 | 状态 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **SEC-GAP-01** | `hub/server.py`<br>`adapters/devicemanager/runtime/server.py` | 维度六 §2（IPC 隔离与探活回环脱敏） | 生产态双监听下，伴随 Unix Socket 启动的 `127.0.0.1:<port>` TCP 监听未设置 `health_only` 门禁；`HubWebServer` 的 TCP 伴随监听仍暴露 `/api/auth/login` 与携带会话后的管理路由。 | 引入 `health_only=True` 硬隔离门禁：生产态伴随 TCP 回环监听**仅响应 `GET /healthz`**，其余任何 `GET`/`POST` 管理或静态路由一律返回 `403 HEALTH_PORT_ISOLATED`。 | Phase 1 已闭环 |
| **SEC-GAP-02** | `hub/server.py`<br>`hub/installer.py`<br>`hub/security.py` | 维度二 §1（密钥领域分离、口令慢哈希与跨重启状态持久化） | `HubWebServer` 直接对明文 `admin-token` 取单次 `SHA-256` 同时充当会话 HMAC 签名密钥与局域网直连登录凭据比对源，且未支持 PBKDF2 慢哈希与可选 TOTP。 | 拆分独立的 `0600` `session-signing.key` 与 `derive_domain_key` 领域派生；在独立于 `state/*.json` 安装记录扫描的 `installer.security_state_dir`（`/data/plugin/plugin-hub/security`）持久化 `lan-auth.json`、`revoked-sessions.json` 与 `risk-freeze.json`；当已存在的 `lan-auth.json` 截断或损坏时严格 fail-closed（`503 AUTH_CONFIG_CORRUPTED`）杜绝静默降级关闭 MFA。 | Phase 1 已闭环 |
| **SEC-GAP-03** | `hub/server.py`<br>`hub/security.py` | 维度二 §2、§3（对端绑定滑动窗口限流、有界吊销与分级风控） | `/api/auth/login` 无暴力破解限流；`revoked_tokens` 为无界内存集合；缺少只针对已认证高频高危变更的分级加权风控与极端跨源并发破坏熔断锁。 | 落地单调时钟 `LoginRateLimiter`（局域网直连 `trusted_proxy=False` 时强制绑定真实 TCP 对端地址，忽略自报 `X-Real-IP`）、有界且 `0600` 落盘的 `BoundedRevocationStore`（上限 1024 条自动淘汰）以及写 `0600` `risk-freeze.json`（`423`）的 `GraduatedRiskController`。 | Phase 1 已闭环 |
| **SEC-GAP-04** | `hub/server.py`<br>`adapters/devicemanager/runtime/server.py` | 维度二 §1、维度八 §1（入口通道绑定与跨源防御） | 会话令牌载荷未绑定签发入口通道（`app_proxy` vs `lan_direct`）；状态变更 `POST` 仅比对 `X-CSRF-Token`，未联合校验 `Sec-Fetch-Site` / `Origin` 与 JSON 未授权冗余字段。 | 会话载荷纳入 `channel` 与认证保障等级 `aal`，跨入口混用立即拒绝；全部变更端点联合校验 `Sec-Fetch-Site`、`Origin`、`X-CSRF-Token` 与 `allowed_keys` 白名单字段。 | Phase 1 已闭环 |
| **SEC-GAP-05** | `hub/server.py`<br>`adapters/devicemanager/runtime/server.py` | 维度四 §1、§3（描述符级防符号链接与原子落盘） | 读取 `admin-token`、`native-access.json`、`session.key` 使用常规 `Path.read_text/read_bytes`，缺少 `O_NOFOLLOW` + `fstat` 常规文件及硬链接计数核验；`500` 异常分支直接拼接原始异常字符串。 | 统一通过 `O_NOFOLLOW` + `fstat`（核验 `S_ISREG`、`st_nlink == 1`、inode 一致性）读取敏感凭据，使用 `O_CREAT \| O_EXCL \| O_NOFOLLOW` + `fsync` + `os.replace` 原子写入 `0600` 私密状态文件；脱敏全部 `500` 响应。 | Phase 1 已闭环 |
| **SEC-GAP-06** | `adapters/pcbackup/xiaomi-pcbackup.conf` | 维度一 §4、维度八 §3（严禁通配 CORS `*`） | 旧 Nginx 反代模板遗留 `add_header Access-Control-Allow-Origin "*" always;`，违背零信任同源与精确回显红线。 | 移除 `xiaomi-pcbackup.conf` 中的通配 `Access-Control-Allow-Origin "*"`；NAS 端 `pcbackup` 走同源访问，PC 本地伴随服务（`127.0.0.1:19303`）仅在校验 Origin 白名单与伴随令牌后精确回显请求源。 | Phase 1 已闭环 |
| **SEC-GAP-07** | `hub/native_entry.py`<br>`hub/installer.py` | 维度六 §1（受管插件全量隔离会话桥接与分期门禁） | `native_entry.py` 仅桥接 `/apps/devicemanager`，其余 7 款第一方插件缺少独立会话头、路由级大体积请求上限、业务查询参数白名单透传与分期启用门禁；`installer.py` 部署恢复运行时未同步复制 `hub/services/`。 | 扩展 `MANAGED_APP_BRIDGES` 覆盖全部 8 款受管插件的独立 Unix Socket、独立 Cookie/Session Header、已认证大请求路由上限（`pcbackup` 计划/分片、`dockerctl` Compose）与业务查询参数白名单转发（剥离固件 `token`）；对 7 款分期交付 M5c 插件按清单 `firstPartySocketBridge: true` 显式门禁启用（`devicemanager` 默认启用）；安装器同步部署 `hub/services/`。 | Phase 1 已闭环 |

---

## 2. M5c 第一方业务后端安全边界与契约落盘矩阵

| 阶段 | 业务插件 | 核心安全控制与业务契约要点 | 状态 |
| :--- | :--- | :--- | :--- |
| **Phase 2** | `115sync`<br>`aliyundrivesync` | App ID 内存态先验后存；115 扫码先经 `qrcodeapi.115.com/get/status/` 对账再换牌并强校验信封；`accessToken` 过期自动经 `refreshToken` 续期重试；任务、分片传输账本与跨轮次增量上传清单按 `(provider, account_id)` 严格隔离，下载 `.part` 附 SHA-1 摘要防中文/同前缀碰撞且严禁无账本拼接，CDN 字节流支持合法 JSON 文件按长度+SHA-1 校验落盘，服务重启中断任务自动归一为可恢复断点；退出接口强校验 `wipeLocalData` JSON 布尔类型（`400 INVALID_BOOLEAN`）。 | Phase 2 已闭环 |
| **Phase 3** | `pcbackup`（NAS 端 + PC 本地伴随服务） | NAS 端严禁暴露 `/api/select-folder` 或触碰宿主机路径，提供分片增量同步、基于 `manifestGeneration` 的过期/被取代会话拦截（`409 STALE_BACKUP_SESSION`）与类别 B `confirming -> completed` 完整性确认；PC 本地伴随服务固定回环绑定 `127.0.0.1:19303`，实现 `OPTIONS` 预检、PNA 响应头、`X-PCBackup-Companion-Token` 校验、`2xx` 与 `401/403` 精确回显已白名单 `Origin` 及 `deviceScope: "local_pc"`。 | Phase 3 已闭环 |
| **Phase 4** | `dockerctl`<br>`webdav` | `dockerctl` 全链路参数数组调用（`shell=False`），双重拦截 `miot_central` 停删与策略降级，拒绝 Compose `$VAR`/`${...}` 变量插值展开绕过并强校验能力/安全选项与数据池挂载沙箱；`webdav` 零明文回显连接凭据、将已存密码绑定远端 `(scheme, host, port)` 源（变更地址或账号且留空密码时返回 `400 CREDENTIALS_REENTRY_REQUIRED` 防凭据外带）、阻断内网/元数据 SSRF，并内置 `1h`/`6h`/`24h` 后台周期调度器。 | Phase 4 已闭环 |
| **Phase 5** | `qbittorrent`<br>`motrix` | 下载保存目录强制锚定 `DataPoolSandbox`，`motrix` 第一方探活端口隔离于 `18123`（防与 `8080` 引擎 RPC 冲突）；下载 URL 与磁力附属 `xs`/`as`/`ws`/`tr`（含 `udp://`/`ws://`/`wss://`）及 `x.pe` 全面实施 SSRF 拦截；qBittorrent HTTP 种子按请求唯一 `tags` 精确对账；`GET /api/status` 实时同步引擎进度、速率与类别 B 落盘完整性确认；`deleteWithFiles=true` 在删引擎记录前拉取文件清单清理且严格保护未被任务写入的预存同名文件。 | Phase 5 已闭环 |
