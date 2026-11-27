# PC 增量备份 Windows 伴侣端设计、使用与验收规范

本文档定义 `pcbackup` 独立 Windows 伴侣客户端（`companion/pcbackup/`）的安全边界、交互流程、便携发行验真方式与验收分层。本专项文档仅适用于 `pcbackup`，不向全仓其他插件扩散。

## 1. 定位与边界

- **核心定位**：面向单一合法机主，在 Windows 电脑上通过独立的绿色便携桌面程序，与已获 root 权限的小米 NAS `pcbackup` 后端协同，实现**单向非破坏增量备份**到 `/nas/pool0/<owner>/data/` 下的指定目录。
- **不追求的能力（Out of Scope）**：高权限 Windows 服务与开机后台免登录运行、VSS 卷影复制打开锁定系统文件、双向同步或镜像删除、跨设备 P2P 穿透中继与商用自动更新平台。
- **彻底退役旧回环设计**：已永久删除旧版 `127.0.0.1:19303` 本机回环 HTTP 服务、`X-PCBackup-Companion-Token` 及页面 CSP `connect-src` 例外。Windows 伴侣端**不开启任何入站 TCP/HTTP 监听端口**；GUI 单实例激活通过 Win32 原生 `Local\` 命名互斥体与事件（`CreateMutexW` / `CreateEventW`）实现。

## 2. 安全边界与通信模型

1. **仅出站 HTTPS 与严格 TLS 证书指纹固定**：
   - 配对信息采用 Hub Web 端在认证后生成的 10 分钟单次性配对串：`XMHUB-PAIR-V1:<base64url-json>`，其中明确包含 `https://...` 访问地址、`pairCode`、过期时间以及 NAS 局域网 HTTPS 端口（默认 `:18443`）叶证书的 `DER SHA-256` 指纹（`certSha256`）。
   - `PinnedHTTPSConnection.connect()` 在每次新建 TLS 连接完成握手后、**发送任何 HTTP 请求行、请求头或 Bearer 凭据之前**校验服务端叶证书 `DER SHA-256`。若不匹配，立即断开并报错（零字节泄漏）；同时拒绝明文 HTTP 降级与所有 `3xx` 重定向。
2. **Scoped Bearer Token 与路由白名单**：
   - 配对兑换成功后 NAS 颁发每设备独立的高熵随机不透明 Bearer 令牌（NAS 持久化其 `SHA-256` 哈希，不保存明文；独立于 Hub 30 天管理员会话，Web 登出或会话过期不影响已配对电脑继续同步）。
   - Windows 本机通过当前用户作用域的 Windows DPAPI（`CryptProtectData` / `CryptUnprotectData`，`dwFlags=0`，绝不使用 `CRYPTPROTECT_LOCAL_MACHINE`）加密保存至 `secrets.dpapi`，从不保存 NAS 管理员密码或 Hub Cookie。
   - Hub 网关（`hub/server.py`、`hub/native_entry.py`）与 `pcbackup_service.py` 双层强制执行**方法+路径精确白名单**（仅允许 `companion/exchange`、`companion/heartbeat`、`companion/jobs`、`jobs/session`、`jobs/plan`、`jobs/chunk`、`jobs/commit`、`companion/job-state`），严禁伴侣令牌访问 Hub 管理接口、吊销接口或 `/apps/pcbackup/api/status` 等管理端路由；服务端对每次计划、分片与提交校验 `job.deviceId == auth_device_id` 与实时吊销状态。
   - 浏览器跨源头（`Origin` / `Sec-Fetch-Site: cross-site`）与 `app_proxy` 通道均禁止进入伴侣 Bearer 模式。
3. **本机目录授权权威与路径边界**：
   - Windows 伴侣独立管理本机已授权目录清单及稳定 `sourceId`，心跳时向 NAS 仅上报只读投影（`sourceId`、`displayName`、`displayPath`、`available`、`revoked`）。NAS 网页端只能从已授权 `sourceId` 中下拉选择，禁止任意文本框路径回指。
   - 扫描阶段使用 `realpath` / `normcase` / `commonpath` 与 `O_RDONLY | O_NOFOLLOW` 校验文件位于授权根内；自动过滤 OS 保护目录（`$RECYCLE.BIN`、`System Volume Information` 等）与可配置临时文件规则（默认 `*.tmp`、`~$*`、`*.crdownload`、`*.part`、`Thumbs.db`、`desktop.ini`）；**默认正常备份普通隐藏点文件**（如 `.gitignore`、`.env.example`）；自动跳过符号链接、NTFS 联接点（Junction）、云盘占位脱机文件及保留 `.del` 后缀文件名并向任务详情汇报明确跳过原因。
   - 本地暂停（全局或单任务）与本地目录撤销独立生效，不受 NAS 远端 `trigger` 指令绕过；本机取消配对或 NAS 吊销设备均**绝不删除**已写入 NAS 数据池的历史备份文件。

## 3. 快速使用指引

1. **生成一次性配对串**：在 Hub Web 打开「PC 增量备份 → 已配对 Windows 伴侣设备 → 生成配对串」，确认局域网 `https://<NAS-IP>:18443` 地址与证书指纹，复制生成的 `XMHUB-PAIR-V1:...`（10 分钟内有效，单次使用后作废）。
2. **启动并配对 Windows 伴侣**：解压便携包 `xiaomi-pcbackup-companion-<version>-win-x64.zip` 至任意本机目录，双击 `xiaomi-pcbackup-companion.exe`（或使用同目录下的 CLI 工具 `xiaomi-pcbackup-cli.exe`）：
   - 在「**1. 连接与配对**」粘贴配对串并点击「验证 TLS 指纹并配对连接」。
   - 在「**2. 本机已授权目录**」点击「选择并授权本机目录…」，选中要备份的文件夹并确认授权。
3. **创建任务与日常同步**：
   - 在 Hub Web「新建单向增量备份任务」选择已配对电脑、该电脑已授权目录、`FolderBrowserModal` 选定 NAS 目标目录与同步频率。
   - 伴侣端支持后台增量分块（默认 4 MiB/分片、每批最多 1000 文件支持 50,000+ 文件量级、2 路并发、`/api/jobs/session` 断点续传、写入前版本防拼接保护及可重建的 SQLite 本地哈希缓存），也可点击「立即增量备份」或「完整校验扫描」。
   - 默认单向非破坏同步：Windows 本机删除文件不会删除 NAS 上的备份副本。需要恢复文件时，请直接通过局域网 **SMB 共享**或**小米 NAS 官方客户端**打开任务对应的 `/nas/pool0/<owner>/data/...` 目标目录，按原始子目录结构直接复制取回。

## 4. 便携打包产物与签名验真边界

- **正式 Windows x64 产物形态**：`PyInstaller` `--onedir` 便携目录经确定性打包为 `xiaomi-pcbackup-companion-<version>-win-x64.zip`，解压后包含共享 `_internal/` 运行时的双入口：
  - `xiaomi-pcbackup-companion.exe`：Windows 桌面 GUI 入口（无控制台黑窗闪现，支持高 DPI 缩放、4 面板标签页与 `pystray` 系统托盘、可选 HKCU `Run` 键开机自启）。
  - `xiaomi-pcbackup-cli.exe`：命令行与 CI 自动化入口（`pair` / `authorize-dir` / `list-dirs` / `status` / `sync` / `pause` / `resume` / `autostart` / `unpair`）。
- **项目 P-256 签名 vs Windows Authenticode 诚实声明**：
  - 构建脚本（`scripts/build_pcbackup_companion.py`）产出 `companion-release.json`、`companion-release.json.sig`、`.zip.sig`、`companion-public.pem`、`companion-public.sha256` 及 `SHA256SUMS.txt`，使用本项目 ECDSA P-256 私钥签名并可通过 `scripts/verify_pcbackup_companion.py` 脱机验签。
  - 清单中明确标注 **`"authenticodeSigned": false`** 与 `"signatureType": "project-p256-detached"`。当前发行包**未购买/未附带微软受信任 CA 签发的商业 Authenticode 代码签名**，因此用户在 Windows 首次双击运行时系统弹出 Microsoft Defender SmartScreen 提示属正常预期；请在确认 `companion-public.pem` SHA-256 指纹与分离签名验证通过后再放行运行。
  - PR 阶段 GitHub Actions `windows-companion-e2e` 作业使用当次临时生成的 `ci-ephemeral-test-key` 进行端到端验证，该密钥仅作 CI 检验用途，不用于正式个人发行。

## 5. 常见问题排查与当前验收等级

- **TLS 证书指纹变化被阻断**：若你在 NAS 上手动更换、删除重建或替换了 `:18443` 局域网 `lan-cert.pem` 证书，所有已配对伴侣端会触发 `TlsPinMismatchError` 并自动进入 `tls_mismatch` 阻断态且拒绝发送旧令牌；请在核对新证书无误后，于 Hub Web 中吊销旧设备授权并重新生成配对串完成绑定（原 NAS 已提交备份数据保留，只需在同目标目录重建或继续任务即可）。
- **`.del` 结尾文件未出现在 NAS**：因 NAS 侧将 `.del` 保留为历史墓碑后缀，伴侣扫描器会明确跳过 `.del` 结尾源文件名并在任务「跳过/失败明细」如实列明原因，不会静默伪装已上传。
- **本地 SQLite 缓存损坏**：`cache.sqlite3` 仅作加速层；若遭遇断电损坏，`CacheDB` 会自动将其隔离重命名为 `cache.sqlite3.corrupt.<ts>` 并重建新库，配合「完整校验扫描」自动与 NAS 对齐。

| 交付与验证分级（按 `VALIDATION.md`） | 适用范围 | 范围与当前证据边界 |
| :--- | :--- | :--- |
| **`发行产物闭环`（CI 等效环境，临时测试密钥）** | Windows 伴侣独立便携包（`.exe` / `.zip`） | 1. 网关/后端与伴侣端跨平台单元及实时 TLS E2E（`tests/test_pcbackup_backend.py`、`tests/test_pcbackup_companion.py`）；<br>2. GitHub Actions `windows-latest` 锁定 PyInstaller 构建 `--onedir + ZIP` 便携包、P-256 分离签名验真（`verify_pcbackup_companion.py`），并脱离仓库以独立 `xiaomi-pcbackup-cli.exe` / `xiaomi-pcbackup-companion.exe` 跑通真文件同步、NTFS 联接点跳过、MITM 零字节泄露、中途强杀断点续传、部分提交不重传健康文件、SQLite 损坏自愈、DPAPI 加密与 Win32 单实例验证（headless CI Session 0 下 `trayAvailable: false`）。 |
| **`离线联调闭环`** | Hub Web `PcBackupWorkbench` | 4 环境无头浏览器走查（`scripts/ui_smoke_walkthrough.py --strict`）与前端类型/单测/构建门禁通过；保留 `pcbackup-wip-banner` 诚实标示，不渲染伪下载按钮。 |
| **`WIP / 部分实现`** | 面向普通用户的正式分发与一键安装链路 | 服务端已提供 `--companion-release-manifest` / `COMPANION_RELEASE_MANIFEST`（默认 `<plugin data>/companion/companion-release.json`）及 `companionRelease` 投影，但机主长期 P-256 私钥签发与正式 GitHub Release 分发通道待补齐（当前仅 CI 临时测试密钥）。 |
| **`实机验收通过`（待执行）** | RP05 真机与真实 Windows 10/11 桌面端 | 在获得机主明确授权的 **RP05 真机**（`:18443` LAN HTTPS、SMB/小米 App 恢复）及真实 **Windows 10/11 桌面环境**人工验收图形界面交互、系统托盘通知、HKCU 自启动重启恢复与 SmartScreen 体验。 |
