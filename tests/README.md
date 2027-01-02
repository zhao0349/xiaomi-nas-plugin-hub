# 测试目录说明

本目录包含 Xiaomi NAS Plugin Hub 的 Python 后端、打包发布、安装运维与构建门禁测试，以及对应的前端桥接测试脚本和 RP05 Lua 夹具；前端纯状态逻辑的单测则就近存放在 `frontend/src/`。

## 常用运行命令

在仓库根目录执行（Windows PowerShell 建议显式附带 `-X utf8`）：

- **全量后端与构建门禁测试**：`python -X utf8 -m unittest discover -s tests -v`
- **单个测试文件**：`python -X utf8 -m unittest tests/test_hub_server.py -v`
- **前端纯逻辑单元测试**：`npm run test:unit`
- **Hub 桥接与导航兼容测试**：`node tests/hub_bridge.cjs`
- **4 环境 UI 严格巡检**：`python -X utf8 scripts/ui_smoke_walkthrough.py --strict`

**跨平台运行边界**：部分测试用例仅覆盖小米 NAS Linux 宿主机机制，在 Windows 下会自动跳过，完整覆盖以 Linux CI 为准。

- **POSIX 宿主机专属（`os.name == "posix"`）**：Unix Socket 代理属组权限、`pw_gid` / `fchown` 文件属主控制、`/bin/sh` 部署入口、`pass_fds` / `/proc/self/fd` / `renameat2` 安全导出发布等。
- **外部工具依赖**：NVR 音视频转换及有限历史播放准备测试依赖本机安装 `ffmpeg` 与 `ffprobe`；`test_frontend_build_gate.py` 与 `tests/hub_bridge.cjs` 依赖 Node.js 与已安装的 `node_modules`。

## 目录文件导航

### 1. Hub 核心底座、安装运维与入口桥接

| 文件 | 覆盖范围与测试重点 |
| :--- | :--- |
| `test_hub_server.py` | Hub HTTP 服务、LAN TLS 与认证限流、CSRF、数据池沙箱、所有内置插件的闭环及 Unix Socket 代理 |
| `test_hub_installer.py` | `.mihub` 解包与 ZIP-Slip 防护、Ed25519 验签、注册表冲突回退、全插件安装/卸载与 `--clean-*` 分级清理 |
| `test_hub_deploy.py` | `hub.deploy` 只读预检、首次部署公钥钉扎、带锁安装与升级回退、账号自动识别、密码重试与卸载边界 |
| `test_install_script.py` | 根目录 `install.sh` 一键引导脚本的官方公钥绑定、多源回退、验签解包、账号探测、升降级/修复分流与安全防线 |
| `test_hub_update.py` | 稳定版指针校验与一键签名升级（含镜像清单核验） |
| `test_hub_diagnostics.py` | 诊断导出 Schema v2 白名单、`systemctl show`/Socket/`/healthz` 探活、日志脱敏与体积预算、CLI 与 HTTP 契约一致性 |
| `test_native_entry.py` | 小米原生入口投影、`hub_bridge` / CGI 路由隔离、每插件网关令牌、`systemd` 开机恢复与 bridge NAT 边界 |
| `test_plugin_distribution.py` | 市场在线/离线软件源绑定、开发者模式审批、第三方签名覆盖与未签名安装确认流 |
| `test_market_sources_transport.py` | GitHub 签名软件源分支归档拉取与单文件回退 |
| `test_mirror_transport.py` | 官方源 CNB / 动态 GitHub 加速前缀 / GitHub 并发测速选源、SSRF 防护、低速/错包自动回退与下载取消 |
| `hub_bridge.cjs` | `hub/web/navigation.js` 与 `hub/web/app.js` 的桌面 Shadow DOM 内联、移动端 iframe 顶栏与新旧 HTML 契约兼容测试 |
| `native_entry_firmware.lua` | 用于在 RP05 真实 Lua 与 `NasPluginCenter` 环境下验证原生投影行为的固件侧测试脚本 |

### 2. 第一方插件后端

| 文件 | 插件 | 覆盖范围与测试重点 |
| :--- | :--- | :--- |
| `test_devicemanager_backend.py` | `devicemanager` | HTTP/Unix Socket 鉴权、CSRF、源校验与安全边界契约 |
| `test_devicemanager_telemetry.py` | `devicemanager` | 存储挂载丢失与恢复、传感器/计数器基线、RP05 风扇回退与 Docker 统计缓存 |
| `test_devicemanager_history.py` | `devicemanager` | 增量历史游标校验、锁外刷盘、15 分钟合并压缩与 SIGTERM 落盘 |
| `test_devicemanager_ups_policy.py` | `devicemanager` | UPS 300s 掉电策略、`boot_id` 持久化、二次确认与来源归一化 |
| `test_devicemanager_ups_polling.py` | `devicemanager` | UPS UCI 解析、stat 缓存、自适应轮询间隔、低进程基准与切换延迟矩阵 |
| `test_devicemanager_smart_selftest.py` | `devicemanager` | SMART 自检生命周期、休眠保护、电源态解析与日志归因 |
| `test_devicemanager_smart_scheduler.py` | `devicemanager` | SMART 定时自检持久化、去重与休眠前预检控制 |
| `test_devicemanager_hardware_alerts.py` | `devicemanager` | 硬件告警迟滞/冷却/Webhook 升级与后台磁盘采样隔离 |
| `test_dockerctl_backend.py` | `dockerctl` | 存储拓扑、`miot_central` 保护、Compose AST 沙箱、受管二进制下载验签、宿主授权挑战与环境变量清洗 |
| `pcbackup/test_backend_*.py` | `pcbackup` | NAS 端分块增量同步、流式内存与校验、掉电与磁盘满恢复、幽灵会话清理及伴侣端作用域路由 |
| `pcbackup/test_companion_*.py` | `pcbackup`（伴侣） | Windows 伴侣配对包校验、严格 TLS 钉扎、DPAPI 凭据存储、本地 CLI、P-256 验签与端到端 TLS 同步 |
| `test_webdav_backend.py` | `webdav` | SSRF / NAT64 / DNS 重绑定防护、源绑定凭据零回显、`rclone` 停滞看门狗、定时调度与目标目录隔离 |
| `test_download_backend.py` | `qbittorrent` / `motrix` | RPC 鉴权与端口冲突、SSRF 防护、核验指纹与并发删除保护、受管引擎容器生命周期与 bridge NAT |
| `test_cloudsync_backend.py` | `115sync` / `aliyundrivesync` | 二维码登录与 PKCE、双账号隔离、分段进度落盘、分片账本、CDN 断点续传、DNS 钉扎与 SSRF 防护 |
| `test_nvr_backend.py` | `nvr` | 网关控制面 CSRF 与媒体切片授权 Cookie 隔离、范围准备到播放授权的完整链路 |
| `test_nvr_engine.py` | `nvr` | 受管录像引擎启停与退避、录像库切换、时区解析（含 OpenWrt `/etc/localtime`）与每周规则持久化 |
| `test_nvr_media.py` | `nvr` | SQLite 录像索引范围检索、日历与覆盖率统计、Range 下载、G.711 转 AAC HLS 与 compat_aac 导出 |
| `test_nvr_preparations.py` | `nvr` | 有限历史多片段拼接准备、`ffmpeg` / `ffprobe` 解码验证、重叠截断、共享任务租约与导出描述符限额（部分导出用例仅 POSIX） |
| `test_nvr_missing_cleanup.py` | `nvr` | 拷贝至新库后旧库保持未跟踪、缺失清理通知确认及离线存储池索引保留 |
| `test_songloft_local_queue.py` | `songloft` | DLNA 播放队列循环/随机状态、跨端切歌状态交接与 MIoT 空闲保护 |
| `test_micloudbackup_backend.py` | `micloudbackup` | OpenSSL 加密原语与 E2EE 密钥解包、Cookie 过滤与冷换签、私密相册双阶段路径校验、JPEG EXIF 补写、非 WAL 账本与端到端离线同步 |

### 3. 发版、镜像同步、SDK 与仓库门禁

| 文件 | 覆盖范围与测试重点 |
| :--- | :--- |
| `test_frontend_build_gate.py` | Node 工具链、TypeScript 类型检查、前端单测、构建产物新鲜度、公共表单原语禁原生标签门禁与 UI 严格巡检规则校验 |
| `test_docs_hygiene.py` | `scripts/check_docs_hygiene.py` 回归检查，约束长期文档不写入 PR 编号、提交 SHA 与覆盖表越界内容 |
| `test_plugin_sdk_init.py` | 独立插件 SDK `static` 与 `wsgi` 模板初始化及构建校验 |
| `test_bootstrap_release.py` | 首次安装离线归档的公钥绑定、空目录启动与单插件精确构建 |
| `test_catalog_candidate.py` | 单插件与滚动 `plugins` 批量候选发布、幂等重试与跨版本签名目录兼容校验 |
| `test_publish_signed_release.py` | 基于本地裸 Git 仓库的 `hub-stable` / `catalog` 分支晋级、防回退与公开附件摘要校验 |
| `test_release_command.py` | Actions 统一发版（Hub、SDK、伴侣、滚动 `plugins` 单发与 `plugins-changed` 批发、旧版裁剪）与 SDK 新旧下载格式兼容 |
| `test_cnb_mirror_sync.py` | CNB 云原生构建自包含同步脚本、腾讯云内网 OpenAPI 直传、Range 分片回退、验签门控与精简 `main` 镜像 |
| `test_trigger_cnb_mirror.py` | GitHub Actions 轻触发信号、gzip 紧凑清单编解码、`api_trigger_mirror` 触发与构建状态轮询 |
| `test_update_catalog_mirrors.py` | 签名 `catalog.json` 顶层 `githubMirrors` 动态加速前缀热更新、只改加速源防篡改校验与并发变基保护 |

### 4. 共用测试夹具与前端单元测试

- **`tests/_helpers.py`**：完整离线签名目录缓存、样例 `.mihub` 构造、本地 HTTP 服务器启停与 JSON 请求辅助。
- **`tests/_pcbackup_tls.py`**：带 LAN TLS 证书的 live Hub + PC 备份后端夹具，供伴侣端源码与 `.exe` 端到端测试复用。
- **`tests/helpers/devicemanager_backend_fixtures.py`**：设备管家后端测试共用的服务模块加载器与 `mountinfo` 构造辅助。
- **`frontend/src/**/*.test.ts` 与 `adapters/*/frontend/**/*.test.ts`**：涵盖路由前缀与通道判定（`navigation.test.ts`）、工作台纯状态、公共表单原语与组件 SSR/HTML 契约（`pluginWorkbenches.test.ts`）、设备管家控制器与硬件状态（`adapters/devicemanager/frontend/deviceManagerController.test.ts`、`deviceManagerHardwareState.test.ts`）、NVR 状态与连续播放（`nvrState.test.ts`）、诊断接口/摘要与弹窗及主题菜单（`diagnosticsClient.test.ts`）、弹窗栈/滚动锁（`modalStack.test.ts`、`modalScrollLock.test.ts`）、目录浏览（`folderBrowserState.test.ts`）、插件卡片与任务操作（`pluginCardState.test.ts`、`operationState.test.ts`）、弹簧物理与点歌台时钟（`springPhysics.test.ts`、`playbackClock.test.ts`），由 `frontend/scripts/run-unit-tests.mjs` 自动递归发现并执行，无需在 `package.json` 中手工维护清单。
