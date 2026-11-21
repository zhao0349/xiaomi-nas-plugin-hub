# M5d 全端视觉走查、基础无障碍审计与极端场景硬件资源开销评估报告

本文档记录 **M5d** 阶段针对社区插件中心（`hub/web/`）、设备管家（`adapters/devicemanager/ui/`）及全部第一方管理工作台与后端服务的全端真实浏览器/WebView 渲染视觉走查、基础无障碍审计，以及面向小米 NAS（型号 `RP05`、固件 `1.0.9.464`）硬件限制的极端场景资源开销审计与加固结论。

> [!IMPORTANT]
> **2026-11-21 终态验收**：PR #31 已完成 M5c 彻底收束（7 款第一方后端闭环 + 7 份独立 React HyperGlass 静态 UI 构建闭包全链路联调），并通过 `scripts/m5d_visual_walkthrough.py --strict` 四类模拟客户端、**25 幅真实界面截图**零缺陷门禁验证。当前仅余获明确授权后的 RP05 真机实机联调及真实外网账号授权验证，详见[开发交接](HANDOFF.md)。

---

## 1. 四类客户端环境全端视觉走查与嵌套内层控件核验

### 1.1 真实浏览器/WebView 走查矩阵

通过零第三方依赖的 Chromium CDP 自动化走查门禁脚本 [`scripts/m5d_visual_walkthrough.py`](../scripts/m5d_visual_walkthrough.py)，启动真实的 [`hub/server.py`](../hub/server.py)（含小米 App 反代与局域网直连双监听）、[`adapters/devicemanager/runtime/server.py`](../adapters/devicemanager/runtime/server.py) 以及全部 7 款真实第一方 M5c HTTP 服务与其独立打包前端静态闭环 [`adapters/*/ui/`](../adapters/)，在无头 Chromium 内核中渲染并截取 **25 幅真实页面/弹窗状态 PNG 截图**，结合图像识别与 DOM 几何探针逐幅核验外层容器与嵌套内层控件视觉表现：

| 模拟客户端环境 | 视口 / DPR / 交互特征 | 宿主容器模拟条件 | 覆盖主题与关键走查路径（共 25 幅截图） |
| --- | --- | --- | --- |
| **PC 小米 NAS App 容器** | `1280×800`、`1.25x` DPR、指针悬停 | 网关路径归一化 `/C:/plugin/10001/pluginhub/index.html`、宿主 `<html>` 恶意注入 `font-size: 20px`（检验 `rem` 污染隔离）、`#managedPluginView` Shadow DOM 与同源 `<iframe>` 挂载 | 浅色/深色插件中心、搜索框聚焦与内层清除按钮、三段式卸载确认弹窗、Shadow DOM 内嵌设备管家常态 `ADAPTER` 与 `UPS` 断电倒计时置顶态、趋势图最右侧边缘锚定读数条、`<iframe>` 内嵌实建 `dockerctl` 单顶栏去重（`.managed-plugin-bar[hidden]`）与「返回插件市场」关窗闭环 |
| **移动端小米 NAS App WebView** | `360×780`（窄屏下限）与 `390×844`、`3.0x` DPR、5 点触控仿真 | `/plugin/10001/pluginhub/...` 网关会话与受信任客户端头注入 | `360px` 窄屏浅色插件中心卡片流、`390px` 深色设备管家独立页（含 `UPS` 电池倒计时紧急置顶、物理磁盘 `STANDBY` 休眠徽章与容器统计窄屏重排） |
| **桌面端 Chromium 浏览器（局域网直连）** | `1440×900`、`1.0x` DPR、键盘 `Escape` 栈与鼠标 | 局域网直连独立会话登录、`html.no-backdrop-blur` 降级能力类切换、7 款实建独立 UI 闭环通过受信任网关直连实时后端 API（无 `?demo=1`、无跨插件选项卡） | 直连管理口令登录卡片、无背景模糊高不透明磨砂回退态、真实 live `dockerctl` 容器双行说明浮层与镜像排序、live `pcbackup` 桌面端作业与伴侣引导、live `webdav` 连接/任务及嵌套目录弹窗单步 Escape 关闭、live `qbittorrent` 与 live `motrix` 下载队列/限速步进与新建弹窗、live `115sync` App ID 校验 -> ISO-18004 纯白静区深色 SVG 扫码 -> 授权创建任务 -> 双级退出清理弹窗，以及 live `aliyundrivesync` 已连同步视图 |
| **移动端 Chromium 浏览器** | `390×844`、`3.0x` DPR、触控抽屉交互 | 窄屏触控手势与底部抽屉（Bottom Sheet）切换 | Category II 移动端五排居中放大镜滚轮选择器（live Docker 镜像排序）、Category III 深色双行说明底部操作抽屉（live Docker 容器重启策略）、移动端 live PC 备份跨设备防呆引导横幅（自动隐藏桌面本机文件夹按钮） |

### 1.2 图像识别与走查修复的视觉及内层控件问题

在对渲染截图与 DOM 几何探针的联合检查中，定位并修复了以下嵌套内层控件与多端适配问题：

1. **搜索框内层双清除 `×` 图标重叠（[`frontend/src/index.css`](../frontend/src/index.css)）**：`<input type="search">` 在 Chromium/WebKit 内核中输入文字后会自动渲染原生蓝色清除按钮，与右侧绝对定位的自定义 `.hg-search-clear` 按钮发生像素重叠；已显式隐藏 `::-webkit-search-cancel-button` 等原生伪元素，仅保留统一的 HyperGlass 内层清除按钮。
2. **Shadow DOM 子插件深浅色切换与主题监听（[`frontend/src/index.css`](../frontend/src/index.css)、[`frontend/src/DeviceManagerApp.tsx`](../frontend/src/DeviceManagerApp.tsx)、[`frontend/src/components/ThemeProvider.tsx`](../frontend/src/components/ThemeProvider.tsx)）**：打通 `.dm-shell[data-theme]` 令牌变量作用域，同步 `#managedPluginView` ShadowRoot 内部 `.dm-shell` 的 `data-theme` 属性，并在 `ThemeProvider` 未指定 `themeTarget`（顶层独立页面）时监听 `document.documentElement[data-theme]` 变更同步状态，同时保持内嵌 ShadowRoot 子插件的主题隔离。
3. **`360px` / `390px` 窄屏视口隐式横向撑宽（[`frontend/src/index.css`](../frontend/src/index.css)、[`frontend/src/DeviceManagerApp.tsx`](../frontend/src/DeviceManagerApp.tsx)、[`frontend/src/workbenches/M5cWorkbenchHost.tsx`](../frontend/src/workbenches/M5cWorkbenchHost.tsx)）**：窄屏顶栏多按钮文字、`.hg-search-wrap { min-width: 260px }` 以及 CSS Grid 单列 `1fr`（隐含 `minmax(auto, 1fr)`）在长容器/镜像名下将移动端布局视口撑宽；已将窄屏返回按钮文字与顶栏操作收敛为保留 `aria-label` 的紧凑形态，补充 `min-width: 0`，并将窄屏单列网格统一改为 `minmax(0, 1fr)`，在 `360px` 与 `390px` 下均实现 `0px` 横向溢出。
4. **`1280px` PC App 窗口顶栏主机元数据挤压截断（[`frontend/src/DeviceManagerApp.tsx`](../frontend/src/DeviceManagerApp.tsx)、[`frontend/src/index.css`](../frontend/src/index.css)）**：同时展示返回按钮、品牌标题、完整内核版本号、运行时长与刷新时间徽章时，在 `1280px` 宽度下右侧“页面更新于 …”时间戳被挤压截断；已在 `<= 1380px` 断点优先折叠 `.hg-topbar-kernel-detail` 并锁定新鲜度徽章 `flex-shrink: 0`。
5. **自定义复选框未勾选态外框可见度不足（[`frontend/src/index.css`](../frontend/src/index.css)）**：云盘退出清理弹窗与勾选框 `.hg-checkbox-box` / `.hg-check-box` 原先复用极浅分隔线变量 `--border-hairline`（`8%~9%` 透明度），在磨砂卡片底色上外框过淡；已新增独立控件描边变量 `--border-control`（浅色 `rgba(15, 23, 42, 0.28)` / 深色 `rgba(248, 250, 252, 0.34)`），确保未勾选态边界清晰可辨。
6. **深色模式扫码二维码静区防反相核验**：经截图逐像素与计算样式核验，深色模式下云盘授权二维码内层 `.hg-qr-quiet-box` 保持纯白 `rgb(255, 255, 255)` 静区衬底，扫码识别不受深色背景干扰。
7. **CPU 平均负载异构字段防御（[`frontend/src/DeviceManagerApp.tsx`](../frontend/src/DeviceManagerApp.tsx)）**：兼容后端对象结构 `{ load1, load5, load15 }` 与三元数组格式并做数值类型校验，杜绝出现 `undefined` 占位文本。

---

## 2. 基础无障碍审计（Basic Accessibility）

围绕键盘操作、表单控件语义命名、焦点管理与基础对比度要求完成审计与补齐，不引入过度工程化负担：

- **表单与交互控件可访问名称全覆盖（`0` 未命名控件）**：
  - 为 [`FolderBrowserModal.tsx`](../frontend/src/components/FolderBrowserModal.tsx)（新建子目录输入框）、[`DockerWorkbench.tsx`](../frontend/src/workbenches/DockerWorkbench.tsx)（镜像名称与标签输入框）及窄屏仅显示图标或紧凑文案的顶栏返回按钮补齐显式 `aria-label`。
  - 为 [`PcBackupWorkbench.tsx`](../frontend/src/workbenches/PcBackupWorkbench.tsx)、[`DownloadWorkbench.tsx`](../frontend/src/workbenches/DownloadWorkbench.tsx) 与 [`CloudSyncWorkbench.tsx`](../frontend/src/workbenches/CloudSyncWorkbench.tsx) 中的只读目录路径 `<input>` 补齐 `id` 与 `<label htmlFor>` 编程式关联。
- **滚轮选择器空白占位语义修正（[`AdaptivePicker.tsx`](../frontend/src/components/AdaptivePicker.tsx)）**：移动端五排滚轮上下首尾的空白占位槽位原先渲染为无文本 `<button disabled>`，已被无障碍树识别为空白未命名按钮；已改为语义正确的 `<div aria-hidden="true">` 装饰占位。
- **双层叠嵌弹窗键盘 `Escape` 单层关闭与背景隔离（[`WebdavWorkbench.tsx`](../frontend/src/workbenches/WebdavWorkbench.tsx)、[`CloudSyncWorkbench.tsx`](../frontend/src/workbenches/CloudSyncWorkbench.tsx)、[`DownloadWorkbench.tsx`](../frontend/src/workbenches/DownloadWorkbench.tsx)）**：当新建任务弹窗上方叠嵌打开 `FolderBrowserModal` 时，按下一次 `Escape` 仅关闭顶层目录选择弹窗并将焦点归还触发按钮，底层任务弹窗保持打开且表单状态不丢失；同时底层弹窗在子弹窗打开期间标记 `aria-hidden="true"` 并将 `aria-modal` 动态让渡给顶层弹窗，避免屏幕阅读器与审计探针重复暴露被遮挡控件。
- **浅色/深色文本对比度校准（`0` 低对比度告警）**：校准浅色模式下 `.hg-pill-system`（“系统核心”徽章）前景文字色为 `--status-system-text: #0B4FD4`（深色模式 `#60A5FA`），使全部 25 幅走查画面的正文与徽章对比度均稳定满足 `>= 4.5:1`。

GitHub Actions 已接入 `scripts/m5d_visual_walkthrough.py --strict` 硬门禁（断言 `iframeSingleTopbarVerified`、`iframeM5cReturnClosed`、`nestedEscapeSingleLayerDismissal`、`overflowScreens == 0`、`unlabeledControlInstances == 0`、`clippedButtonInstances == 0`、`contrastWarningInstances == 0`、`innerCheckFailureCount == 0`、`consoleErrorCount == 0`、`pageErrorCount == 0`），强制校验搜索内层清除按钮、UPS 滑块与趋势图凹陷舱、深色二维码纯白静区及移动端五排滚轮居中放大镜（`deltaY <= 2.0px`）几何探针，并将走查截图与 `summary.json` 作为 `m5d-visual-walkthrough-evidence` 构建产物保留 7 天备查。

---

## 3. 极端场景 NAS 硬件资源开销审计与加固（非并发压力测试）

### 3.1 目标硬件约束基线（小米 NAS `RP05` / 固件 `1.0.9.464`）

本项审计聚焦单机主家庭 NAS 在**超大文件上传/同步、万级目录遍历、容器超大单行日志输出、多标签页冷启动轮询及突发连接悬挂**等极端场景下对宿主机关键硬件资源的占用上限（不搞脱离单机主场景的 Web 高并发压测）：

- **CPU**：4 核 ARM Cortex-A55，需与官方 `miot_central`、Nginx、Samba 及 UPS 守护进程共享算力，严禁占满全部核心。
- **内存**：约 `3.73 GiB` 物理内存且 **`Swap = 0`**，任何将大文件整体读入内存、无上限派生请求线程或无上限捕获子进程输出的行为都会直接触发内核 OOM Killer。
- **内置闪存（`/data` eMMC）**：寿命与剩余空间敏感，严禁把用户上传的大文件分片暂存到 `/data` eMMC，并须抑制分片传输期间对 `/data` 状态 JSON 的高频写放大。
- **外挂数据池（`/nas/pool0/<owner>/data`）**：只读状态轮询不得向数据池发起目录创建写操作而唤醒处于 `STANDBY` 休眠的机械硬盘；写入前须保留安全剩余空间余量防止写满死机。
- **网络与子进程 IO**：控制后台同步与镜像拉取并发度，防止阻塞局域网管理面与官方云服务通信。

### 3.2 五维硬件开销审计发现与工程加固汇总

| 硬件维度 | 极端场景风险点 | 加固措施与定量上限 | 涉及代码 |
| --- | --- | --- | --- |
| **内置闪存（`/data` eMMC）** | 1. `CloudSyncBackend` 在 `in_nas_dir=False` 时原先将 `.part` 落入 `/data` 账号工作目录。<br>2. 每收到一个 64 KiB 分片或进度 tick 即全量重写并 `fsync` `/data` 下的 JSON 状态与偏移文件，造成数万次闪存写放大。<br>3. `PcBackupBackend` 提交阶段对已在外挂数据池暂存的 `.part` 仍执行二次全量流式拷贝。 | 1. 扩展 `DataPoolSandbox.pool_staging_dir` / `ensure_pool_staging_dir`（保留既有 `pool_mount` 与 `owner_root` 目录权限，`0700` 约束严格限定在 `/nas/pool0/.xiaomi-plugin-hub-staging/<owner>/` 下且支持多段命名空间），将 `CloudSyncBackend` 非内联 `.part` 与 `PcBackupBackend` 暂存统一锚定至外挂池，**`/data` 用户负载暂存字节降为 `0 B`**。<br>2. 因暂存与 `/nas/pool0/<owner>/data` 同属数据池文件系统，`PcBackupBackend.commit_incremental_sync` 在流式 SHA-256 校验通过后优先执行同文件系统 `O(1)` `os.replace` 原子晋升（联合 `-commit.json` 崩溃恢复日志与目标文件 SHA-256 复核保持中断提交可重试），消除大文件二次全量磁盘拷贝。<br>3. 分片进度落盘合并节流：内存态进度实时更新，`/data` JSON 仅在首片、单文件完成、100% 完成、状态迁移、暂停/退出、累计满 `16 MiB` 或间隔满 `5s` 时刷盘，且在持久化 `offsets.json` 或暂停返回前先对本会话全部脏 `.part` 文件执行 `fsync`，严格维持“先数据、后断点”顺序并削减 `> 95%` 闪存写放大。 | [`hub/security.py`](../hub/security.py)<br>[`hub/services/pcbackup_service.py`](../hub/services/pcbackup_service.py)<br>[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py) |
| **物理内存（`3.73 GiB` / `0 Swap`）** | 1. 全部 `ThreadingHTTPServer` 默认对每个连接无限派生线程且无 Socket 超时，连接悬挂或突发重连会耗尽线程栈内存。<br>2. 并发大块 `/api/jobs/chunk` Base64 JSON 解码叠加峰值高。<br>3. `docker logs --tail 200` 遇到无换行超长单行输出（如数百 MiB JSON 转储）时，`capture_output=True` 会全量读入内存。<br>4. 超大目录枚举一次性构造海量列表。 | 1. 在保留 `request_queue_size = 64` 监听队列上限基础上，为 `ZeroTrustPluginHTTPServer`、`HubWebServer` 与 `DeviceManagerHTTPServer` 统一增加有界并发槽位（默认最多 `16` 个并发处理线程）与 `30s` 请求 Socket 超时；超限连接直接由主循环快速返回 `503 SERVER_BUSY` 而不创建新线程。<br>2. `PcBackupHTTPServer` 对 `/api/jobs/chunk` 增加独立解码信号量（最多 `2` 路并发分片解码）并及时释放原始字段引用；提交阶段维持 `64 KiB` 流式缓冲（`tracemalloc` 实测 4 MiB 多分片提交峰值 `< 512 KiB`）。<br>3. `dockerctl` 子进程管道改用有界尾部环形缓冲读取（stdout 上限 `512 KiB`、stderr 上限 `128 KiB`，同时保留 `_sanitized_docker_subprocess_env()` 敏感环境变量剥离），`webdav` 非 `copy` `rclone` 管道改用有界头部缓冲并排空余量。<br>4. `DataPoolSandbox.list_directories`（改用 `os.scandir` 流式扫描）与 `WebdavBackend.list_remote_directories` 默认上限 `500` 项。 | [`hub/security.py`](../hub/security.py)<br>[`hub/server.py`](../hub/server.py)<br>[`adapters/devicemanager/runtime/server.py`](../adapters/devicemanager/runtime/server.py)<br>[`hub/services/pcbackup_service.py`](../hub/services/pcbackup_service.py)<br>[`hub/services/dockerctl_service.py`](../hub/services/dockerctl_service.py)<br>[`hub/services/webdav_service.py`](../hub/services/webdav_service.py) |
| **外挂磁盘休眠与容量余量（`/nas/pool0`）** | 1. 多标签页并发打开设备管家冷缓存 `/api/details` 时会并发触发多次 `lsblk` + `smartctl`。<br>2. 大文件持续上传/下载存在写满数据池风险。<br>3. 需确保持续保持只读列表与状态接口对闲置外挂盘零目录创建写操作。 | 1. `DeviceMonitorBackend.collect_drives()` 复用主干 `_drive_probe_lock` 单飞互斥锁与双重检查缓存（配合严格类型校验），并严格保留 `smartctl -n standby,0`。<br>2. 新增 `DataPoolSandbox.assert_pool_space_available()`，保留 `min(256 MiB, 总容量 5%)` 安全余量，在 `pcbackup` 规划/上传、`cloudsync` 暂存与 `webdav` 下载前提前以 `507 INSUFFICIENT_POOL_STORAGE` 拒绝写入。<br>3. 回归锁定 `DataPoolSandbox.list_directories()`、`WebdavBackend.get_status()` 与 `DownloadBackend.get_status()` 对 `/nas/pool0` **零目录创建写操作**。 | [`hub/security.py`](../hub/security.py)<br>[`hub/services/pcbackup_service.py`](../hub/services/pcbackup_service.py)<br>[`hub/services/cloudsync_service.py`](../hub/services/cloudsync_service.py)<br>[`hub/services/webdav_service.py`](../hub/services/webdav_service.py)<br>[`adapters/devicemanager/runtime/server.py`](../adapters/devicemanager/runtime/server.py) |
| **CPU（4 核 Cortex-A55）** | 1. `DeviceMonitorBackend.collect_docker()` 原先仅对 `docker stats` 做 10s 缓存，但每次 `/api/details` 仍无缓存派生 `docker ps -a` 与 `docker version` 子进程。<br>2. 突发并发局域网口令校验若同时执行多路 `200,000` 轮 `PBKDF2-HMAC-SHA256`，会短暂占满全部 4 颗 A55 核心。 | 1. 为 `collect_docker()` 增加完整响应体 `10s` TTL 缓存与 `_docker_collect_lock` 单飞锁（6 路并发冷启动合并为 `1` 次子进程采集，10s 窗口内后续请求 `0` 子进程派生；失败响应不缓存并沿用脱敏 `"docker unavailable"` 错误摘要）。<br>2. 为 `LanAuthManager` 增加全局 `_PBKDF2_SEMAPHORE(2)` 并集成至无锁且带 `sessionEpoch` TOCTOU 复核的 `_verify_password_material()` 与 `set_custom_password()` 中（配合 `HubWebServer.login_concurrency_guard`），确保最多占用 `2` 颗核心，始终为宿主机核心守护服务保留至少 `2` 颗核心余量。 | [`adapters/devicemanager/runtime/server.py`](../adapters/devicemanager/runtime/server.py)<br>[`hub/security.py`](../hub/security.py) |
| **网络与存储传输 IO** | 1. `WebdavBackend` 执行 `rclone copy` 未限制并发传输路数与内存缓冲，且同一任务连点会重复派生多个并发 `rclone` 进程。<br>2. `DockerCtlBackend` 同时触发多个大镜像 `docker pull` / `docker compose up -d` 会争抢家庭上行/下行带宽与 `/data/docker` 解压 IO。 | 1. 在 `_default_rclone_runner` 执行 `copy` 时显式注入 `--transfers=2 --checkers=4 --buffer-size=4M` 并延续按任务单飞拦截（重复触发返回 `409 TASK_ALREADY_RUNNING`）。<br>2. 为 `DockerCtlBackend.pull_image` 与 `deploy_compose_stack` 增加单飞信号量 `_pull_semaphore(1)`（并发拉取/部署返回 `429 PULL_IN_PROGRESS`）。 | [`hub/services/webdav_service.py`](../hub/services/webdav_service.py)<br>[`hub/services/dockerctl_service.py`](../hub/services/dockerctl_service.py) |

上述五维资源边界均由新增的自动化回归测试 [`tests/test_m5d_a11y_and_resource_bounds.py`](../tests/test_m5d_a11y_and_resource_bounds.py) 逐项覆盖验证。

---

## 4. 真实边界与后续衔接说明

1. **模拟宿主与真机验收边界**：本阶段四端视觉走查基于真实 Chromium 渲染内核配合网关路径重写、宿主 `rem` 字体污染注入、Shadow DOM 与同源 `<iframe>` 挂载、7 款实建独立前端构建闭环及受控第一方后端 HTTP 服务完成；RP05（固件 `1.0.9.464`）真机部署后的实机 `systemd`/`Nginx` 重载、客户端实机渲染与外部 Docker/WebDAV/开放平台 OAuth 联调表现，仍须在获得明确真机部署授权后按批次复核。
2. **M5c 收束与 M5d 终态闭环**：7 款第一方插件的 `adapters/<id>/ui/` 均已接入自研 HyperGlass 独立前端闭包与真实零信任 API 鉴权链路（严格符合 `DEFAULT_CSP` 与单插件隔离约束），并通过 `tests/test_frontend_build_gate.py`、`tests/test_m5c_packaged_backends.py`、`tests/test_m5d_a11y_and_resource_bounds.py` 及 `scripts/m5d_visual_walkthrough.py --strict` 全量门禁。
