# 开发与运行环境限制

本文件是小米 NAS 宿主机、固件机制、硬件资源边界及多端访问入口的长期平台知识库（Wiki）。文档严格区分**已确认平台事实**、**根因尚未完全确认的可复用经验**与**尚未验证的边界**。

- **证据适用范围**：下列观察基于 **小米 NAS RP05（固件 `1.0.9.464`）**、**Windows 小米智能存储桌面客户端（`1.0.9 / extVersion 503`）**、手机端小米智能存储 App WebView 及局域网现代浏览器。设备特定观察不自动推广为所有小米 NAS 机型或未来固件版本的普遍保证。
- **原始证据追溯**（以下固定提交保留已清理的历史原始验收与审计现场，按需查阅）：
  - [RP05 M5 实机采证与复验](https://github.com/zhao0349/xiaomi-nas-plugin-hub/blob/e1a167f14830cfb8d36672dce54fafc0b4174417/docs/RP05_M5_HARDWARE_ACCEPTANCE.md)
  - [旧客户端兼容与桌面壳排查](https://github.com/zhao0349/xiaomi-nas-plugin-hub/blob/e1a167f14830cfb8d36672dce54fafc0b4174417/docs/LEGACY_CLIENT_ACCEPTANCE.md)
  - [首轮单入口故障与对账调查](https://github.com/zhao0349/xiaomi-nas-plugin-hub/blob/e1a167f14830cfb8d36672dce54fafc0b4174417/docs/RP05-ACCEPTANCE-HANDOFF.md)
  - [M5d 资源开销与视觉走查审计](https://github.com/zhao0349/xiaomi-nas-plugin-hub/blob/e1a167f14830cfb8d36672dce54fafc0b4174417/docs/M5D_AUDIT_REPORT.md)
- **核心适配原则**：以完整体验为设计目标，按实际请求来源或宿主能力做精确分流（`switch`）适配——局域网浏览器直连、Windows 桌面客户端内嵌、手机端 App WebView 各自走独立适配通道，**不得为兼容某一端的宿主壳限制而削弱其他端的已有能力**。

---

## 1. 宿主机、固件与硬件资源约束

小米 NAS 是具有特殊固件与分区结构的成品设备，不能照搬通用 Linux 服务器的假设。

### 1.1 系统与工具链基线（RP05 参考）

| 维度 | 已确认平台事实 | 工程约束 |
| --- | --- | --- |
| 系统与 ABI | Poky / Yocto `5.0.3`，Linux `6.6.35-yocto-standard`，`aarch64`，glibc `2.39`，四核 Cortex-A55 | 外部二进制须核对 ARM64 架构、动态链接依赖与许可证，不可直接部署 x86 产物。 |
| 内存与文件系统 | 内核可见内存约 `3.73 GiB`，**无 swap**；`/` 为只读 EROFS；`/etc`、`/home` 为可写 overlay（`/etc` overlay upper 位于 `/data/etc/upper`）；`/data` 为可写 ext4；`/tmp`、`/var`、`/run` 均为 `tmpfs` | 可写 overlay 不保证跨固件 OTA 保留；程序、状态与恢复资源须持久化在项目自有持久化目录（如 `/data/plugin/`、`/data/backup/plugins/`）；避免大体积或无界数据（如大文件分片、解压暂存、无界日志）占用 `tmpfs`（小型、有界、短生命周期的临时文件不在此限）。 |
| 网关与网络基础 | 固件占用 `80`/`443`；IPv4 `INPUT` 默认 `ACCEPT`；Nginx 市场 FastCGI 路由请求体上限 `12 MiB`、读取超时 `90 s`；未带客户端认证的 HTTPS 请求被固件返回 HTTP `400`；Python 默认系统 CA 可正常校验证书 | 长耗时操作（镜像拉取、Compose 部署、同步等）须走异步任务轮询而非同步阻塞；经网关上传的编码后单次请求体须低于 `12 MiB` 上限；不得关闭 TLS 证书校验。 |
| 工具链与路径 | Python `3.12.4`（含 `ssl`、`sqlite3`、`venv`）；systemd `255.4`；OpenSSL `3.2.2`（支持 `-addext`）；`iptables 1.8.10 legacy`（无 `nft`，不应假定存在 `xt_comment` 模块）；内核未启用 `CONFIG_SECURITY` / `CONFIG_SECURITYFS`（无 AppArmor / SELinux）。`openssl`、`systemctl` 位于 `/usr/bin`，`ip`、`iptables`、`ss`、`smartctl` 位于 `/usr/sbin`；Docker CLI 与受管 `rclone` 不在默认 `PATH` 中；默认环境未发现可直接调用的 `pip`、Node.js/npm、gcc/make | 后端与 systemd unit 调用系统及受管工具须使用显式可信路径；依赖在构建环境准备，不把现场联网安装或 `apt` 源可用当作默认假设；不依赖 `nft`、LSM 或 `xt_comment`。 |
| 命令差异 | BusyBox `find` 不支持 `-delete` | 宿主机脚本按设备实际命令选项编写，不默认依赖完整 GNU 工具集。 |
| 外部资源可达性 | 特定网络环境下直连 GitHub / GHCR / Docker Hub 等外部源可能出现超时或极慢 | 在线拉取受管二进制或镜像时，须支持自定义 HTTPS 源 / 镜像前缀，并严格校验摘要或安全镜像名。 |

### 1.2 持久化、存储池、Docker 与启动时序边界

| 边界 | 平台机制与因果 | 工程约束 |
| --- | --- | --- |
| 外挂存储池目录与原厂权限模型 | 机主存储池根目录 `/nas/pool0/<owner>`：<br>1. **常规业务目录 `/nas/pool0/<owner>/data`**：RP05 实机权限 `1770 nassys:<owner>`（无 world 权限），Samba 侧采用 `force user = <owner>`、`directory mask = 0770`。<br>2. **固件动态备份目录 `/nas/pool0/<owner>/bak`**：开启固件动态备份时由固件维护的双盘 RAID1 副本目录。 | 插件须适配原厂数据池既有的**属主、属组及访问权限结构**，不得为了满足自身或第三方容器运行需求擅自修改数据池顶层目录权限（无论是 `chown` 还是 `chmod`）；RP05 固件 1.0.10.499 上，普通目录归机主账户和机主组所有，实测模式有 `0774` 和 `0775`；旧版下载样本归 `nassys`。固件 `/usr/lib/nas/fs/prepare_user` 将「我的文档」「我的照片」及隐藏备份目录 `.AllBackup`、`.AppBackup` 初始化为 `nassys:<owner>`，上传暂存目录 `.temp_upload_dir` 初始化为 `<owner>:<owner>`。在带 sticky 位的 `data` 根目录中，机主无法删除其他属主的直属条目。下载文件及新建用户目录应使用系统为机主账户分配的 UID/GID；不能从账号名中的数字推算 UID。用户业务子目录由用户自行管理，除非有明确固件契约或实机证据，不得假定特定子目录名具有系统预设语义。只读查询严禁自动建目录；**严禁**枚举、挂载、写入或干预 `bak`。 |
| 跨目录重命名（`EXDEV`） | 池根、机主根与 `data` 目录均呈现为 `fuse.cfs` 且 `st_dev` 相同，跨顶层目录执行 `rename(2)` / `os.replace` 仍可能返回 `EXDEV`；底层具体机制（如配额或子卷边界）因 `fuse.cfs` 未返回 project ID 而**尚未确认**。实机已验证在同一目标目录内从隐藏点前缀暂存子目录提交时，`os.replace` 可保持同 inode O(1) 原子晋升（Samba 服务端启用 `hide dot files`）。 | 不能仅凭 `st_dev` 相同假定跨目录原子重命名可行。需要 O(1) 原子晋升的业务暂存区可按需建在目标目录内的隐藏点目录中（用完清理并从目录列表过滤），同时保留流式原子复制兜底。 |
| 厂商 Docker 分区与引擎特性 | `/data/docker` 受固件完整性校验保护，修改原厂组件可能导致重启时分区校验失败并被卸载。RP05 运行 `Docker 20.10.17`（Engine API `1.41`、`overlay2`、systemd `cgroup v2`、RootDir 位于 `/data`），CLI 在 `/data/docker/docker`，未内置 `docker compose` v2 插件，`dockerd` 以 `"iptables": false` 运行。内核与 cgroup 支持 `--read-only`、`--tmpfs`、`no-new-privileges`、`--cap-drop ALL`、`--memory` 与 `--pids-limit`。 | 严禁修改 `/data/docker` 内原厂文件；Compose 二进制由项目在自有目录独立管理并兼容 Docker `20.10` / API `1.41`。不能假定 bridge 容器自动具备 NAT 出网：RP05 已验证在满足转发与路由条件时，单条针对容器子网的 `POSTROUTING MASQUERADE` 规则可恢复出网（**绝不修改 `FORWARD` 链**）。**本项目提供的可选 bridge NAT 补充规则默认不启用，仅在机主明确授权后配置；允许在重启时幂等恢复已获授权的规则，但不得自行扩大授权范围或修改其他宿主机网络规则。** |
| 第三方容器权限兼容风险 | 部分第三方镜像（如 `linuxserver/*` 的 `s6-overlay` 初始化脚本）会对固定默认挂载路径（如 `/downloads`）执行 `chown`，会破坏 `/nas/pool0/<owner>/data` 的原厂权限结构并导致 Samba 与原厂文件服务不可用；此外，容器进程能否写入 `1770` 目录取决于其实际 UID/GID 及附加组是否匹配目录权限。 | 挂载用户数据池时须规避会触发容器初始化递归 `chown` 的默认目录（使用隔离挂载路径），并使下载进程以机主 UID 和机主主组 GID 写入（例如按需透传非零 `(uid, gid)` / `PUID`/`PGID` 与受限 `UMASK`；具体容器参数与 `s6-overlay` 所需最小能力按镜像按需配置，未探测到有效属主时拒绝启动）。 |
| 官方目录对账与 MPK 边界 | 官方市场刷新时，`plugincenter` 会将用户 `<uid>.list` 与 `/data/plugin/server.list` 比对，把额外未识别条目标为下架并执行 `uninstall_offline`，随后 CGI `control=info` 查询报 `5000` 错误；补齐健康检查或 `scripts/control` 无法阻止该下架。固件虽有本地 MPK 安装路径，但仅用于系统插件，无证据表明社区 P-256 签名包可通过该路径登记。 | 禁止采用未经验证的直接写入官方 `.list` 方案，也不修改共享 `server.list`、官方公钥或更新渠道保活；任何新增原生入口投影机制须先经实机兼容性验证（现行读取层投影机制见 [原生入口机制与契约](NATIVE_ENTRY.md)）。 |
| 启动时序与恢复链路 | RP05 启动存在三个关键时序特征：<br>1. systemd 初始 unit 扫描早于 `/etc` overlay 挂载，仅靠常规 `enable` 可能无法在初始启动事务中拉起自定义服务；`data.mount` 为动态挂载记录，无对应静态 unit 文件。<br>2. 固件后期触发 `systemctl daemon-reload` 后虽可见自定义依赖，但**不会重新执行**已到达的 `multi-user.target` 启动事务；且外挂池 `/nas/pool0` 就绪明显晚于 overlay，固件后期还可能再次拉起 Nginx / Docker。<br>3. 固件 Cronie `crond.service` 在 `/etc` overlay 就绪后可读取 `/etc/cron.d/` 下的 `@reboot` 条目（**文件名不得包含 `.`**），且执行任务前会先 `chdir($HOME)`；若固件升级（OTA `01.sysclean`）清空了重定向的 `root` 主目录（如 `/home/rootx`），未显式声明 `HOME=/` 的任务会报 `ERROR chdir failed` 并跳过执行。 | 恢复链路同时包含 systemd 受管恢复单元与 `/etc/cron.d/xiaomi-plugin-hub-restore`。`/etc/cron.d/xiaomi-plugin-hub-restore` 须显式声明 `HOME=/` 以防止 OTA 清理主目录后 `@reboot` 跳过执行；`@reboot` 恢复脚本须防重入、有界等待目标/外挂池与必需固件服务就绪、执行 `daemon-reload` 并拉起恢复服务；`Type=oneshot` 恢复单元内不得同步阻塞等待排序在其后的服务启动；恢复日志通过 `logger` 写入 journal，避免写满 `tmpfs` `/var/log`。 |
| 代理、Unix Socket 与任务驻留 | 插件中心与业务后端经独立 Unix Socket 接入 Nginx；耗时的传输、断点与调度须驻留 NAS 后端。 | root 服务、`www-data` 代理、父目录遍历权限与 socket 权限须配套；服务 active 不等于经真实代理访问成功；前端关闭、挂起或重载不能中断后台任务。 |

### 1.3 硬件资源约束与适配经验

面向 `4 核 Cortex-A55 + 3.73 GiB 内存（无 Swap）+ 内置 /data eMMC` 的单机主硬件条件，后端设计与实现应遵循以下资源保护目标（括号内为当前已验证有效的适配经验，具体实现按模块架构按需选用，不强求唯一写法）：

- **内存有限且无 Swap，避免无界内存占用**：控制服务端并发处理规模与连接超时，防止连接悬挂或突发重连耗尽内存；对输出长度不可控的子进程（如容器日志）采用有界缓冲读取而非无上限整段缓冲；大文件校验、传输与海量目录枚举采用流式或分页/有界方式处理。
- **保护内置闪存（`/data` eMMC）寿命与空间**：避免将大规模用户传输分片暂存至 `/data`；高频传输进度更新应抑制不必要的频繁写盘（如内存实时更新、按字节/时间间隔或状态边界合并刷盘）；可恢复传输的断点持久化须保持**先落盘数据、再记录断点**的一致性顺序。
- **减少高频探测开销与机械硬盘误唤醒**：只读状态与目录查询不对 `/nas/pool0` 执行建目录写操作；大写入前应预留存储安全余量防止写满死机；对 `lsblk`、`smartctl`、`docker` 等高频重复探测可采用单飞互斥 + TTL 缓存，并在磁盘健康读取中尊重休眠态（如 `smartctl -n standby,0`）。
- **控制计算与 IO 资源竞争**：限制慢哈希等高算力操作及大镜像拉取、外部同步等重 IO 任务的并发竞争（如按需使用并发限流、传输路数限制等），始终为原厂核心服务（`miot_central`、Nginx、Samba、UPS 监控）保留可用资源。

---

## 2. 前端与小米客户端宿主约束

小米官方客户端内嵌环境不是普通浏览器标签页，Windows 桌面端与手机端内部实现存在显著差异。

### 2.1 客户端已知宿主行为与处理边界

| 宿主行为 | 性质 | 处理边界 |
| --- | --- | --- |
| 桌面壳给页面路径附加盘符，导致相对请求落到 `/C:/plugin/...` | 已确认事实 | 从入口配置获取明确的 `assetBase`，同时处理有/无尾斜杠入口，不假定 `window.location` 等于真实 NAS 地址。 |
| `_self` 顶层导航会替换整个 Electron 宿主窗口，且仅在 `<a>` 点击回调中 `preventDefault()` 不能保证宿主不抢先接管导航 | 已确认事实 | App 内视图切换使用 `<button>` 并限定在本项目容器内，不使用 `<a>` 触发宿主顶层导航。 |
| 桌面端裸 `/index.html` 入口打不开 | 已确认事实（上游与实机印证） | 原生入口页面 URL 须带 hash 路由（如 `/index.html#/`）并配套 `src/ui/config`。 |
| 桌面首页将 `get_app_list` 中不可移除应用与 `plugin_list` 中已安装插件直接拼接，元数据重复归类会显示两个入口 | 已确认事实 | 针对桌面客户端类型（`DEV_TYPE` 2/3/4）与手机端（`DEV_TYPE` 1）区分列表分类元数据，避免同一入口落入两个集合且不开放原厂卸载入口。 |
| 官方插件分端路由并存两种模式（百度网盘共用 `index.html` 按客户端切 hash 路由；迅雷全端共用 `/xunlei.cgi#/home`） | 已确认事实 | 不据此假定官方只支持单一入口形态，新增原生入口投影前按目标端实机核验。 |
| 固件图标 CGI 声明 `image/png`，SVG 内容会导致破图标 | 已确认事实 | 原生入口图标须提供 PNG；业务页面内部图标不受此限制，可正常使用 SVG。 |
| 首屏无样式闪烁 | 已确认事实 | 属于资源加载时序问题而非宿主固有缺陷，由前端保证样式与主题的同步初始化顺序。 |
| 跨 NAS 重启仍保持打开的旧客户端页面可能返回 `403`，重启客户端后恢复 | **可复用经验（根因尚未完全确认）** | 排障与重启恢复验收时须区分旧页面缓存状态与新打开页面，不将旧页面 `403` 直接误判为恢复失败。 |

服务端默认发送同源 CSP（`script-src 'self'; style-src 'self'`、`base-uri 'none'`）与 `X-Frame-Options: SAMEORIGIN`。前端产物须满足严格 CSP，不为省事全局放宽 `unsafe-inline`、`unsafe-eval` 或取消框架限制。

### 2.2 Windows 桌面端（`1.0.9 / extVersion 503`）内核与 `micro-app` 专属约束

根据 Windows 桌面客户端打包产物的静态分析，其运行基座为 **`Electron 35.7.2` + `Chromium 134.0.6998.205` + `Vue 3.5.18` + `ee-core 4.0.0` + `@micro-zoe/micro-app 1.0.0-rc.24`**。底层浏览器内核具备完整现代 Web 特性（`backdrop-filter`、Shadow DOM、ES Module、Web Crypto 均原生可用），实机异常源于 `ee-core` + `micro-app` 宿主壳的包装行为：

| 机制 | 桌面端已证实行为 / 经验 | 桌面入口专属处理原则（不影响其他端） |
| --- | --- | --- |
| `file://` 壳与跨源请求头 | 主窗口以 `file://` 载入，`micro-app` 包装后的 `fetch` 发出 `POST` 时携带空/`null`/`file://` `Origin` 与 `Sec-Fetch-Site: cross-site`；手机端 WebView 直接载入 `https://<nas>` 为同源。 | 在已验签认证的 `app_proxy` 通道正常同源校验基础上，额外兼容非网页宿主来源及配套 `cross-site`，继续拦截不受信任的外部 `http(s)://` 来源；`lan_direct` 保持严格同源。 |
| `micro-app` 沙箱与 `<iframe>` 冲突 | 宿主通过 `<micro-app iframe="" disable-sandbox="false" router-mode="state" destroy="true">` 嵌入插件；壳内再嵌 `<iframe>` 会触发盘符相对路径错误、`X-Frame-Options` 与跨源阻塞。 | 仅对桌面宿主入口将业务工作台切至 Shadow DOM 内联适配器挂载；手机端与局域网浏览器保留各自原有路径。 |
| 动态 ES Module 全局域隔离 | 动态 `<script type="module">` 可能在 `rawWindow`（`file://`）而非 `microAppWindow` 执行，读取不到 `__MICRO_APP_PUBLIC_PATH__`。 | 内联挂载时显式向 `uiAdapter.mount(root, ctx)` 透传 `assetBase` 与运行上下文，并兼容跨全局域解析适配器。 |
| `ShadowRoot.append()` 与 CSS 重写 | `micro-app` 对 `DocumentFragment.prototype.append` 的包装错误地调用 `Element.prototype.append`，导致 Shadow DOM 中调用 `append()` 可能抛出 `Illegal invocation`；CSS 作用域器会改写未标记的样式选择器。 | Shadow DOM 容器插入统一使用 `appendChild()`，内部 `<link rel="stylesheet">` 保留 `ignore="true"`。 |
| Shadow DOM 相对单位 | `rem` 仍以宿主文档根字号为基准，宿主字号变化可能导致插件界面尺寸失真。 | 建立插件自身可控的字号与布局基准（兼顾无障碍缩放，不必强行锁死全部字号），不假定 Shadow DOM 能隔离所有继承属性和相对单位。 |
| 静态资源缓存复用 | **可复用经验（根因尚未完全确认）**：更新内嵌脚本后，`micro-app` 可能继续复用旧版导航或业务脚本。 | 静态脚本与样式 URL 附加版本查询参数（`?v=...`），并确保网关桥接放行该查询键。 |
| 路由与返回键拦截 | 宿主 `pluginHistoryGuard` 在多窗口下拦截 `history.back()`/`go(-1)`，`micro-app` 接管 `proxyLocation`。 | 桌面内联模式下，「返回插件市场」优先调用宿主注入的 `onReturn()` 回调，不触发历史栈回退。 |
| 全局样式与深浅色锁泄漏 | 宿主全局注入 `user-select: none`、`*:focus-visible { outline: none }`、`font-family: MiSans`，并固定写入 `localStorage.currentColor = 1`。 | 在 Shadow DOM 内主动恢复文本可选中、`focus-visible` 焦点环与字体声明，主题属性绑定至宿主容器节点而非强写宿主 `document`。 |
| 窗口关闭即销毁 | `destroy: true` 使关闭插件窗口后前端沙箱与内存状态立即释放。 | 耗时任务、断点、队列与调度完全驻留后端。 |
| LAN / P2P 动态地址切换 | 客户端在 `https://<lan-ip>:443` 与本地 P2P 回环代理 `https://127.0.0.1:<port>` 之间切换。 | 前端绝不硬编码主机名或 `:443`，始终基于 `assetBase` 与网关前缀构造请求。 |

---

## 3. 多入口 `switch` 分流与安全上下文约束

### 3.1 三类前端入口分流策略

| 入口类型（识别依据） | 架构与能力边界 |
| --- | --- |
| **局域网浏览器直连（`lan_browser`）**<br>独立 HTTPS 监听（如 `https://<nas>:18443/`） | 完整浏览器体验基准：独立顶层页面与真实 URL 直开各插件，保留完整 DOM/History/多标签/安全上下文 Web API，**不引入微前端或桌面壳降级分支**。 |
| **Windows 桌面 App 内嵌（`desktop_micro_app`）**<br>检测到 `__MICRO_APP_ENVIRONMENT__` / `__MICRO_APP_PUBLIC_PATH__` | **专属 `switch` 兼容分支**：在不改核心业务代码的前提下，启用 Shadow DOM 内联挂载、显式 `assetBase` 透传、跨全局适配器查找、`appendChild()`、`ignore="true"` 与 `onReturn()` 回调。 |
| **手机小米 App WebView（`mobile_app_webview`）**<br>经固件代理网关打开且无桌面微前端标识 | 保留同源嵌入流程（支持同源 `<iframe>` 与无冲突 CSS/ESM），复用显式基址与返回清理，不套用桌面 `micro-app` 兜底。 |

### 3.2 服务端双通道来源差异

- **`app_proxy` 通道**：承接经小米固件认证与项目网关转发的客户端流量。在正常同源校验基础上，针对经过可信认证链路的客户端请求，额外兼容空、`null`、`file://`/`app://` 等非网页宿主 `Origin` 及相应跨站请求元数据，同时继续拒绝不受信任的外部网页来源。
- **`lan_direct` / `lan_panel` 通道**：承接独立局域网浏览器管理入口流量。保持严格的 Web 同源策略，依据请求来源与目标 origin 校验同源关系，并结合 `Sec-Fetch-Site` 等请求元数据实施来源检查（具体校验规则以 [全仓安全共识](SECURITY_ARCHITECTURE.md) 与服务端实现为准）；不自动继承 App 固件身份，也不信任前端自行声明的账号头。回环健康探活端口仅作最小探活用途（`health_only=True`）。

### 3.3 HTTP 安全上下文、Cookie 隔离、本机伴侣访问与 Web 能力适配

- **安全上下文**：明文 `http://<lan-ip>[:port]/` 不是安全上下文（不同于 `localhost`）。局域网直连提供独立 HTTPS 监听（支持自签证书与替换为自定义证书），不以明文 HTTP 裸跑作为方案；但须注意，**仅使用自签名 HTTPS 并不自动保证所有高级 Web API 可用，证书仍需被客户端信任才能获得完整安全上下文**。
- **Origin 与 Cookie 边界**：不同协议、主机或端口属于不同 origin，不假定 App 与直连面板共享登录态或 `localStorage`；但 Cookie **不以端口隔离**（RFC 6265 §8.5），不能靠更换端口隔离插件会话。
- **浏览器访问本机环回伴侣服务的跨源与本地网络权限边界**：
  - 注：项目早期的 `pcbackup` `127.0.0.1:19303` 本机环回监听原型已正式退役并从仓库清理（现行 Windows 伴侣改为仅出站固定 TLS 指纹直连 NAS Hub HTTPS 网关，零本地监听端口，规范见 [PC 备份伴侣规范](PCBACKUP_COMPANION.md)）。下列通用 Chromium PNA/LNA 机制总结仅作为平台参考保留：
  - NAS 页面请求用户电脑本机环回服务（如 `http://127.0.0.1:<port>`）属于跨源及本地网络访问场景，须遵守以下 CORS 规律：
    1. 浏览器发出的 CORS `OPTIONS` 预检请求不携带自定义业务鉴权令牌，因此预检阶段仅校验 `Origin` 白名单与 `Host`，不能要求携带正式请求的业务令牌；
    2. 仅对通过 `Origin` 白名单校验的请求精确回显 `Access-Control-Allow-Origin` 与 `Vary: Origin`（禁用通配符 `*`，严禁对未授权来源或所有 `403` 响应无条件回显来源）；
    3. Fetch API 本身不一定能直接区分 CORS 拒绝、网络不可达与浏览器权限拒绝；对已命中 `Origin` 白名单的正式请求（含业务鉴权失败的 `401`/`403`）一致回显 CORS 头，可避免将正常的服务端鉴权错误误判为网络不可达。
  - **Chromium 版本机制演进**：Chrome 142 起推出基于用户授权提示的 Local Network Access（LNA）机制替代早期依赖预检头的 Private Network Access（PNA），且嵌入式 `iframe` 在 LNA 下涉及 Permissions Policy 委托；而当前小米桌面客户端基于 Chromium 134。应按目标宿主实际行为适配本地网络访问机制，不将已废弃的 PNA 专用响应头固化为永久平台要求。
- **高级 Web 能力适配**：
  - `ES Module` 等已实际使用的能力以现有构建与验收为准；`File System Access`、`Async Clipboard`、`Service Worker`、`Web Worker`、`Wasm` 等能力按 `CSS.supports()` / API 检测与安全上下文按需使用，不在启动时批量探测或申请权限。
  - 背景模糊等视觉特性不得仅凭 App 身份禁用；若特定宿主下确实不可用，在消费页面按需提供可读性等价的替代样式。
  - 浏览器本地目录选择不等同于 NAS 服务端目录选择，且无法在关闭浏览器后持续扫描本机文件；NAS 目录操作由已授权后端提供。
  - 后续新增入口、宿主兼容功能或高级 Web API 时，按实际变更补充验证并记录条件与结果。

---

## 4. 尚未确定的平台能力与兼容性边界

以下平台特性尚缺乏充分实机证据，不应预先作出支持或不支持的结论：

- 固件 OTA 后，自定义 overlay 内容、持久化资源及自动恢复机制的保留情况。
- 手机端小米智能存储 App WebView 的具体内核版本及高级 Web API 支持范围。
- 桌面端与手机端在 LAN、P2P、蜂窝等不同接入方式下的协议、宿主行为与资源访问差异。
- SMB 客户端对服务端隐藏点目录的默认可见性及相关配置影响。

涉及上述能力时，按实际消费场景进行针对性验证；未确认的能力不得视为平台保证，也不得仅因缺少证据而认定其不可用。
