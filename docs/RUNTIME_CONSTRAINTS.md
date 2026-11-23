# 开发与运行环境限制

记录日期：2026-11-23（基线建档 2026-11-08，补充 M5 第一轮与第二轮洁净签名包实机验收、Windows 桌面客户端打包分析及上游交叉印证）。适用于本项目后端、前端以及三类访问入口的设计与维护。

旧前端已证明市场与设备管家可以在真机运行，Windows 和手机端主要流程均已通过验收；旧前端修复到此停止。未合并的首屏闪烁补丁 PR #22 已关闭并保留分支，不再推进部署或验收。已知闪烁属于实现缺陷，不能据此判定客户端天生不能正常显示页面。

当前前端架构以**完整体验为设计目标，按实际请求来源或宿主能力做精确分流（`switch`）适配**：局域网浏览器直连、Windows 桌面小米智能存储客户端内嵌、手机端小米智能存储 App WebView 内嵌各自走独立适配通道，**不得为了兼容桌面端微前端包装限制而削弱局域网浏览器或手机端已有能力**。

`192.168.x.x` 只是直连方式的示意，不是硬性地址或协议要求；实际可按需求选择局域网 IP、可解析主机名、端口和可信 HTTPS，不把明文 HTTP 作为完整体验必须兼容的最高边界。

## 证据范围与使用方式

- **本机与真机实测**：RP05 固件基线 `1.0.9.464`（含 2026-11-21 M5 首轮实机测试记录，见 [RP05 M5 全量实机验收](RP05_M5_HARDWARE_ACCEPTANCE.md)）；Windows 客户端实装包为 `1.0.9 / extVersion 503`；手机端小米 App WebView 已实测 7 款 M5c 工作台正常渲染且设备管家 UPS 策略可成功保存（与 PC 端报错形成对照组）。
- **静态运行包核查**：对 Windows 客户端公共应用打包产物（Electron + Vue + `micro-app`）的只读结构分析，未接触任何账号凭据、私密数据或进行进程注入；所有实测限制见下文专属章节。
- **上游交叉印证**：参考 `lvmaple/minas_plugin`、`nijez/xiaomi-nas-plugin-market` 与 `mizuka-wu/minas-appstore` 公开文档中关于 RP05 `dockerd` 出网规则与 `systemd` 单元行为的实踩经验（仅作技术机理对照，未复制或分发 `minas-appstore` 代码；真机行为仍以本项目 RP05 复验为准）。
- **待验证**：`HW-01`~`HW-07` 与 `HW-09`（含正式签名包 `cron.d @reboot` 恢复、NAT 跨重启重放、Compose `v2.40.3` 安装与 `compose up`、Motrix/qBittorrent 受管容器部署与属主不变性、目标目录内 `os.replace` 同 inode 晋升及 TOTP `aal2`）已完成自动化实机验收；当前剩余待验项为「Windows 新版桌面内联路径（`b8b6f9a`）与手机端/P2P/蜂窝链路实机手工走查、外部 WebDAV 服务端与 115/阿里云盘真实开放平台账号联调、以及 SMB 客户端视角的 `.xiaomi-pcbackup-staging` 默认隐藏可见性」，未实测项继续按待验证处理。客户端、固件或入口协议改变后，重新检查实际受影响的项目。

历史现场与故障链见 [RP05 验收交接](RP05-ACCEPTANCE-HANDOFF.md)、[单入口验收](NATIVE_ENTRY.md) 和 [旧前端验收](LEGACY_CLIENT_ACCEPTANCE.md)。上游测试、普通 Chrome 测试和本项目实机验收分别记录。

## 后端：不能按完整通用 Linux 服务器假定

### 当前系统基线

| 项目 | 已记录或本轮核对的结果 | 开发影响 |
| --- | --- | --- |
| 系统与 ABI | Poky / Yocto `5.0.3`，Linux `6.6.35-yocto-standard`，`aarch64`，glibc `2.39`；历史硬件记录为四核 Cortex-A55 | 本机 Windows 或普通 x86 Linux 上能运行的二进制不能直接部署；外部程序需核对 ARM64、动态依赖与许可。 |
| 资源 | 内核可见内存约 `3.73 GiB`，当前无 swap | NAS 不承担前端构建工具链；后端采样、任务并发与缓存按实际工作量安排，不把用户数据盘容量当作系统内存或 `/data` 可用空间。 |
| 文件系统 | `/` 是只读 EROFS；`/etc`、`/home` 是可写 overlay（上游记录 `/etc` overlay upper 位于 `/data/etc/upper`）；`/data` 为可写 ext4 | 可写 overlay 不等于任意系统改动能跨固件升级保留，且 `/etc` overlay 挂载与 systemd 初始扫描的先后关系直接影响开机恢复；程序、状态与恢复资源须持久化在项目自有 `/data/plugin/` 目录，并在冷启动只读核查 `/etc` overlay 挂载时序。 |
| 存储配额与跨目录重命名 | 2026-11-21 RP05 实测：外挂池 `/nas/pool0/.xiaomi-plugin-hub-staging/` 与 `/nas/pool0/<owner>/data/` 虽具有相同 `st_dev`，`os.replace` 仍返回 `EXDEV` | Linux 下不同 ext4 Project Quota ID 或独立子卷/挂载点跨目录 `rename(2)` 会触发 `EXDEV`。需要 O(1) 原子晋升的业务暂存区（如 `pcbackup`）须放在目标目录内的隐藏点目录中（按需创建、用完清理且从目录列表过滤），同时保留流式原子复制兜底。 |
| Docker | 客户端在 `/data/docker/docker`（默认 PATH 未配置 `docker`），**固件未内置 `docker compose` v2 插件**；实机配置确认固件 `dockerd` 以 `"iptables": false` 运行 | 通过项目可探测或在线按需拉取部署自管 `/data/plugin/dockerctl/bin/docker-compose`（面向 RP05 `Docker 20.10.17` 默认锁定官方 ARM64 `v2.40.3` + SHA-256，支持自定义 HTTPS 源，不改动 `/data/docker`）；受管下载引擎坚持 `bridge` 隔离 + `127.0.0.1` 回环绑定 + 按引擎最小权限配置（Motrix `--read-only --tmpfs --cap-drop ALL --user <uid>:<gid>` 且配置挂载 `/data`；qBittorrent `s6` 最小 4 项 init 能力，**数据目录挂载于隔离路径 `/nas-data`、严禁挂入 `/downloads` 以规避 LinuxServer init `chown`**，强制注入 `PUID`/`PGID`/`UMASK=007`；双方在 POSIX root 未探测到有效宿主机 `data_root` 非零 UID/GID 时 `DATA_POOL_OWNER_UNKNOWN` 拒绝启动）+ `/data >= 768 MiB` 门槛；`U4c` 与第二轮实机均已实证 `FORWARD=ACCEPT` 下单条 `POSTROUTING MASQUERADE` 即可通网且重启可重放（**绝不修改 `FORWARD`**，默认关闭）。 |
| Python | `3.12.4`；可找到 `ssl`、`sqlite3`、`venv`、`ensurepip` 模块 | 模块存在不代表安装依赖、TLS 访问或所有子功能已经验证；按实际使用验证，不假定开发机环境可直接复用。 |
| 工具与安装 | 当前 PATH 有 `bash`、`sh`、`find`、`apt`、`apt-get`、OpenSSL、Nginx、systemd、smartctl；未找到 `pip/pip3`、Node/npm、gcc/make、dnf/opkg | 不能写成“系统没有任何包管理器”；同样不能仅凭 apt 存在就假定源、软件包与系统升级可用。依赖在构建环境准备，不把现场联网安装当作默认部署流程。 |
| 命令差异 | 已记录 BusyBox `find` 不支持 `-delete`，本轮帮助输出也未列出该选项 | 脚本按设备实际命令选项编写；不要默认 GNU 全套工具、常见 shell 扩展或工具路径。 |

这些数据是该设备的基线，不是全部机型的最低规格承诺；本轮没有安装软件包或测试构建工具链。

### 持久化、服务和厂商边界

| 边界 | 证据与必须遵守的约束 |
| --- | --- |
| 厂商 Docker 分区校验 | 既有设备维护中，直接替换 `/data/docker` 内的 runc 曾导致重启时整分区校验失败并被卸载。不能因为当前挂载可写就覆盖其中的程序；需要适配时使用项目目录及独立服务配置。本插件阶段没有再次复测该破坏性行为。 |
| 程序与数据归属 | 程序版本放在受管 `releases/`，`current` 指向当前版本；会话材料、配置、任务、历史与断点独立持久化。回退程序不覆盖新数据，卸载按各插件契约保留数据。`/run`、临时目录不承担长期状态。 |
| 外挂存储池目录结构 | 机主存储池根目录为 `/nas/pool0/<owner>`，常规用户文件与自建目录位于 `/nas/pool0/<owner>/data`（RP05 实机为 `1770 nassys:<owner>`，无 world 权限；Samba 侧采用 `force user = <owner>`、`directory mask = 0770`；子文件夹由用户自由增删改名，不存在官方硬编码的 `MiShare` 系统目录，只读状态/列目录严禁自动创建预设目录，root 服务代建业务子目录须继承 `data_root` 的 `(uid, gid)` 与组写权限且绝不允许容器擅改顶层 `data` 属主）；开启动态备份后的双盘 RAID1 副本位于 `/nas/pool0/<owner>/bak`，由小米 NAS 固件自行维护，本项目插件不得枚举、写入或干预 `bak` 目录。 |
| 固件生成的目录 | `/home/<user>/plugin/...`、原生列表和 UI 软链有固件生命周期，不能当作唯一持久来源。已有恢复代码不等于本项目已完成真实重启/OTA 验收；数据池挂载和网络就绪也需与启动流程协调。 |
| 官方目录对账 | 实机官方刷新曾把额外原生条目判为下架并卸载。本项目现用认证读取扩展组合唯一 `pluginhub` 入口，子插件按项目托管状态管理。不能恢复为逐插件写入官方列表，也不修改共享 `server.list`、签名公钥或官方更新渠道来保活。 |
| systemd 能力 | 本机首次 unit 加载完成于 2.57 s，固件预初始化随后挂载 `/etc` overlay，约 6.87 s 登记 active。`data.mount` 为动态挂载记录，无静态 unit 文件。默认 graphical.target 依赖 multi-user.target；`U1b` 两次重启对照已证实固件 `crond.service` 在 overlay 就绪后读取独立 `/etc/cron.d/` `@reboot` 条目并成功拉起恢复服务与市场。 | 采用独立 `/etc/cron.d/xiaomi-plugin-hub-restore`（`@reboot` + 有界等待、systemd 重载、拉起恢复与市场），详细因果链、权限与卸载边界见 [HW-09 启动故障的因果链与修复方案](RP05_M5_HARDWARE_ACCEPTANCE.md#hw-09-启动故障的因果链与修复方案) 及 [步骤 5b 实施方案](RP05_M5_HARDWARE_ACCEPTANCE.md#4-步骤-5b-至-7-细化实施方案)。 |
| 代理与 Unix socket | 市场和设备管家目前通过独立 Unix socket 接入现有 Nginx。root 服务、`www-data` 代理、父目录与 socket 权限要配套；服务 active、root 能访问 socket，均不能代替经真实代理访问成功。见 [服务模板](../adapters/hub-store/xiaomi-plugin-hub.service)。 |
| 认证与写操作 | 固件先认证账号，项目桥接再查白名单；入口不可见不等于禁止访问。每个业务服务继续验证自己的会话与 CSRF，不能以 UI 隐藏、客户端账号头或跨插件共用令牌代替。见 [认证桥接](../hub/native_entry.py)。 |
| 安装与扩展 | 社区目录和包继续验签；本项目签名不等于固件原生 MPK 信任。保留声明式安装与单一生命周期管理者，不为了适配任意插件开放任意安装 shell。 |

前端无论从 App 还是 Chrome 打开，都不能解除这些后端边界。耗时任务、断点与定时调度留在后端；关闭、挂起或重载前端不能成为任务运行的必要条件。

## 前端：小米 App 内嵌不是普通 Chrome 标签页

下面是实际遇到的行为，主要来自上述 Windows 客户端；手机端主要流程已通过，但不能据此认定两端内部实现完全一致。

| 已确认的问题 | 后续重写的边界与处理方向 |
| --- | --- |
| 桌面给页面路径加盘符，导致相对 API 请求落到 `/C:/plugin/...`，返回 HTML 后 JSON 解析失败 | 从入口配置取得明确的资源/API 基址。构建 `base: './'` 本身不能解决宿主路径改写；同时处理有/无尾斜杠入口。不能假定 `window.location` 就是真实 NAS 页面地址。 |
| `_self` 链接导航曾替换整个 Electron 宿主，丢失主程序标题栏和插件关闭按钮；锚点可先被宿主接管 | App 内部页面切换限定在本项目视图/路由与插件容器内。不要用宿主顶层导航完成子页面切换；外部链接、新窗口和返回行为按宿主适配并验证。 |
| micro-app 把 `ShadowRoot.append()` 错误封装为 Element 方法，抛出 `Illegal invocation` | API 名称存在不代表宿主封装后的调用语义等同浏览器。把已知适配放在宿主接入层；现有 `appendChild()` 是已验证的局部解决，不据此禁用全部 Shadow DOM 或现代 DOM API。 |
| 宿主改写动态 CSS 选择器，导致 Shadow DOM 内样式不匹配；内部样式表的 `ignore` 标记绕过改写后恢复 | 新框架须验证真实产物中的样式挂载、分包与动态加载。该标记是当前 micro-app 接入细节，不是通用 Web 标准，也不应变成所有资源默认绕开宿主。 |
| Shadow DOM 内的 `rem` 仍取宿主文档根字号，造成文字明显放大 | 隔离样式作用域不等于隔离所有继承和单位。建立可控字号/布局基准，限制全局样式、portal、弹层和焦点操作的作用范围，保留宿主控制按钮。 |
| 固件图标 CGI 声明 `image/png`，原 SVG 内容导致破图标 | 原生入口图标使用匹配响应类型的 PNG。这不证明业务页面不能使用 SVG，不能把原生图标通道的问题推广到所有前端图标。 |
| 桌面把两份应用列表拼接，入口分类错误时显示两个市场 | 入口协议属于宿主适配；保持一个 `pluginhub`，不要靠清客户端缓存或重复登记来修复。 |
| CSS 尚未就绪就展示组件，出现无样式闪烁 | 属于加载时序缺陷，不能写成宿主限制。新前端自行保证必要样式/主题的就绪顺序；旧前端不再继续修补。 |

具体复现、修复与已通过范围见 [旧前端验收](LEGACY_CLIENT_ACCEPTANCE.md)；相关实现见 [资源路径](../hub/web/navigation.js)、[当前组件接入](../hub/web/app.js) 和 [原生列表读取扩展](../adapters/hub-store/native-read.lua)。这些是新架构必须处理的问题，不要求照搬旧实现。

当前 [市场服务](../hub/server.py) 和 [设备管家服务](../adapters/devicemanager/runtime/server.py) 发送同源 CSP（脚本、样式、连接默认限制在自身来源，`base-uri 'none'`）及 `X-Frame-Options: SAMEORIGIN`。这是现有服务策略，不是“App 不支持所有 iframe / 动态脚本”的证据。重写时核对 Vite 模块、动态导入、运行时注入样式、worker 和独立插件页是否符合最终响应头；不要为省事全局添加 `unsafe-inline`、`unsafe-eval` 或取消认证/框架限制。

React / Vite 已有技术选型已落地全量 8 款独立闭包并在手机端及无头 Chromium 四端通过验证。下文进一步整理对 Windows 桌面端正式包（`1.0.9 / extVersion 503`）公共框架层只读分析得出的专属宿主约束；桌面 Electron 仍不代表插件拥有 Node.js、任意本地文件或 Electron 原生桥接权限，手机端 WebView 具体版本号亦仍待真机采集。

### Windows 桌面端（`1.0.9 / extVersion 503`）内核与 `micro-app` 专属限制

桌面端运行基座为 **`Electron 35.7.2` + `Chromium 134.0.6998.205` + `Vue 3.5.18` + `ee-core 4.0.0` + `@micro-zoe/micro-app 1.0.0-rc.24`**。因此桌面端浏览器内核本身完全具备现代特性（`backdrop-filter` 毛玻璃、Shadow DOM、ES Module、Web Crypto 均原生可用），实机异常全部来源于 `ee-core` + `micro-app` 宿主壳叠加引入的专属包装行为，而非浏览器内核过旧：

| 类别 | 桌面端已证实机制（静态包只读分析） | 针对桌面入口的专属处理原则（不影响其他端） |
| --- | --- | --- |
| 主窗口 `file://` 与跨源请求头 | 生产态通过 `ee-core` `loadFile(...)` 以 `file://` 协议载入桌面壳（`webSecurity: false`），`micro-app` 的 `fetch` 包装最终委托 `rawWindow.fetch` 发出请求，导致 `POST` 携带 `Origin: file://`（或 `null`）+ `Sec-Fetch-Site: cross-site`；手机端 WebView 直接载入 `https://<nas>` 为同源。 | 仅在服务端已验签认证的 `app_proxy` 通道按来源 `switch` 放行非网页应用宿主来源（空/`null`/`file://` 等）与配套 `cross-site`，继续拦截外部 `http(s)://`；`lan_direct`/`lan_panel` 保持 100% 严格同源。 |
| 非迅雷插件统一跑在 `micro-app` 沙箱中 | 宿主通过 `<micro-app iframe="" disable-sandbox="false" router-mode="state" destroy="true">` 嵌入外部插件；在此壳内再嵌 `<iframe>` 会触发盘符相对路径错误、`X-Frame-Options: SAMEORIGIN` 与跨源 `contentDocument` 阻塞。 | 仅对桌面宿主入口将 7 款 M5c 工作台全部切至 Shadow DOM 内联适配器挂载（与 `devicemanager` 一致）；手机端与 LAN 浏览器仍保留各自原有渲染路径。 |
| 动态 ES Module 全局域隔离 | 动态插入 `<script type="module">` 时，脚本可能在 `rawWindow`（`file://`）而非 `microAppWindow` 执行，读取不到 `__MICRO_APP_PUBLIC_PATH__`；且 `import` 模块绑定所在全局对象可能不同。 | 由市场内联挂载逻辑在 `uiAdapter.mount(root, ctx)` 显式透传 `assetBase` 与运行上下文，并兼容跨全局域解析 `XiaomiNasPluginUI`。 |
| `ShadowRoot.append()` 与 CSS 重写 | `micro-app` 补丁把 `DocumentFragment.prototype.append` 错误转调 `Element.prototype.append` 导致 `Illegal invocation`；CSS 作用域器会重写未带标记的样式规则选择器。 | Shadow DOM 容器插入坚持使用 `appendChild()`，内部 `<link rel="stylesheet">` 保留 `ignore="true"`。 |
| 路由与返回键拦截 | 宿主 `pluginHistoryGuard` 在多窗口下拦截 `history.back()`/`go(-1)`，`micro-app` 在 `router-mode="state"` 下接管 `proxyLocation` 并要求将首屏 hash 拆分到 `default-page`。 | 桌面内联模式下，「返回插件市场」按钮优先执行宿主注入的 `onReturn()` 回调切回市场视图，不触发宿主导航或历史栈回退。 |
| 全局 CSS 与深浅色锁泄漏 | 宿主全局样式含 `html, body { user-select: none }`、`*:focus-visible { outline: none }`、`body { font-family: MiSans }`，并固定写入 `localStorage.currentColor = 1`。 | 在 Shadow DOM 容器内主动恢复交互区文本可选中、`focus-visible` 焦点环与字体声明，并将主题属性绑定至宿主容器节点而非强写宿主 `document`。 |
| 窗口关闭即销毁 | `destroy: true` 导致用户关闭插件窗口后沙箱与内存状态立即释放。 | 保持耗时任务、断点、队列与定时调度完全驻留 NAS 后端，前端不承担持久化责任。 |
| LAN / P2P 动态地址切换 | 客户端通过 `getBaseURL()` 在 `https://<lan-ip>:443` 与本地 P2P 回环代理端口 `https://127.0.0.1:<port>` 之间切换。 | 前端 API 与资源请求绝不硬编码主机名或 `:443`，始终基于 `assetBase` 与网关重写前缀构造。 |

## 多入口适配：按请求来源 `switch` 分流原则

### 三类前端入口与按来源 `switch` 策略

| 入口类型（识别依据） | 目标架构与能力边界 |
| --- | --- |
| **局域网浏览器直连（`lan_browser`）**<br>独立 HTTPS 监听（如 `https://<nas>:18443/`） | 完整浏览器体验基准：独立顶层页面与真实 URL 直开各插件，保留完整 DOM/History/多标签/安全上下文高级 Web API，**完全不引入任何微前端或桌面壳兼容性降级分支**。 |
| **Windows 桌面 App 内嵌（`desktop_micro_app`）**<br>检测到 `__MICRO_APP_ENVIRONMENT__` / `__MICRO_APP_PUBLIC_PATH__` | **针对性 `switch` 兼容分支**：在不改业务核心代码的前提下，专属启用全部 8 款插件 Shadow DOM 内联挂载、显式 `assetBase` 透传、跨全局适配器查找、`appendChild()`、`ignore="true"` 样式与 `onReturn()` 回调返回。 |
| **手机小米 App WebView（`mobile_app_webview`）**<br>经固件代理网关打开且无桌面微前端壳标识 | 保留已在实机验证通过的同源嵌入流程（支持同源 `<iframe>` 与无冲突 CSS/ESM）；仅复用显式基址与返回消息清理，无需强行套用桌面 `micro-app` 特殊兜底。 |

### 后端通道 `switch` 与安全边界

- **两条严格解耦的服务端请求通道**：
  - `app_proxy` 通道（固件 Nginx + `NAS_AUTH_METHOD=3` CGI 认证 + 白名单 + `0600` 每插件独立 `gateway-proxy-token` + 独立插件会话 + `X-CSRF-Token`）：在此高信任前置链路之上，仅放行空、`null` 及 `file://`/`app://` 等非网页宿主 `Origin` 与配套 `cross-site` 元数据，继续严厉拒绝任意外部 `http(s)://` 跨源站点，并在网关拒绝 403 时输出不含任何令牌/域名/账号/IP 的单行脱敏诊断日志以便现场核查三端差异。
  - `lan_direct` / `lan_panel` 通道（HTTPS 局域网直连登录及其转发子插件链路）：保持 100% 严格 Web 同源策略（`Origin == Host` 且 `Sec-Fetch-Site` 仅限 `same-origin` / `none`），强制口令 + 可选 TOTP 登录与独立通道绑定令牌；原 `127.0.0.1:18119` 保持纯探活 `health_only=True`。

共享业务状态、API 客户端和组件源码，环境差异全部收敛在入口分发与运行时上下文层，不维护两套业务逻辑。前端静态产物仍在开发机/CI 构建，NAS 运行时不新增 Node.js 依赖。

局域网直连只是去掉宿主封装，仍受浏览器权限、同源策略、服务端 CSP、设备性能和用户偏好约束。浏览器高级 API 面向的是运行浏览器的电脑/手机；选择本机目录不等于选择 NAS 服务端目录，更不等于能在关掉浏览器后持续扫描电脑文件。NAS 目录操作由已授权后端提供。

### HTTP 局域网地址不等于完整的安全上下文

`http://192.168.x.x[:port]/` 不是 `http://localhost` 或回环地址的特例，默认不能按安全上下文承诺功能。为保证 `Secure` 会话 Cookie、现代剪贴板与 `window.isSecureContext` 正常生效，局域网直连服务应提供独立 HTTPS 监听（自动生成持久化自签证书并支持替换自定义证书，或按可信证书接入），不以要求用户降低浏览器安全策略或明文 HTTP 裸跑作为方案。依据：[MDN 安全上下文](https://developer.mozilla.org/en-US/docs/Web/Security/Defenses/Secure_Contexts)。

| 能力类别 | 普通 Chrome 直连的条件 | App 内嵌的当前结论与适配方向 |
| --- | --- | --- |
| 毛玻璃、背景模糊、复杂动效 | 按 CSS 特性和实际合成/滚动效果使用；GPU、性能和减少动态效果偏好仍有影响 | **未验证支持或不支持**。逐项检测并在实际宿主观察；不能仅凭 App 身份禁用。 |
| 本机文件/目录选择与写回 | File System Access 需要相应 API、安全上下文、用户操作及授权；不是任意路径读写。见 [Chrome 官方说明](https://developer.chrome.com/docs/capabilities/web-apis/file-system-access) | 具体选择器和授权路径待验证；不可用时按业务需要提供普通文件选择、下载等替代路径，不能伪称替代路径具备完整目录权限。 |
| 系统剪贴板 | Async Clipboard 需要安全上下文，并受权限/交互等限制。见 [MDN Clipboard](https://developer.mozilla.org/en-US/docs/Web/API/Clipboard_API) | 待验证宿主权限、焦点和嵌入策略；不可用时可保留可选中文本或手动粘贴入口。 |
| 离线缓存 / Service Worker | 需要安全上下文及正确的 origin、scope；登录页、含令牌 HTML 与私有 API 不能简单整站离线缓存。见 [MDN Service Worker](https://developer.mozilla.org/en-US/docs/Web/API/Service_Worker_API) | 尚未验证。没有明确消费场景时不提前实现；不能让核心管理流程依赖其必然存在。 |
| ES Module、动态导入、Web Worker、Wasm、图形加速 | 依具体 API、响应头、资源地址、浏览器与设备而定 | 当前旧前端通过不证明新构建产物可用，也不证明这些能力不可用；在首个实际使用页面验证对应能力。 |
| 新窗口、全屏、下载、拖放、流式连接 | 仍需处理浏览器权限、用户操作和网络失败 | App 行为待逐项验证，不能假定与桌面 Chrome 一致；后端任务与前端连接生命周期分离。 |

背景模糊只作为能力适配的例子。当前**没有证据认定小米 App 不支持高斯模糊**，也**没有规定缺失时必须使用半透明或纯色块**。具体替代视觉在消费该效果的页面开发时决定；保持可读性、操作含义和主要流程。`CSS.supports()` 只能说明语法支持，不能代替实际渲染验证；背景根等因素也会影响效果，见 [MDN backdrop-filter](https://developer.mozilla.org/en-US/docs/Web/CSS/Reference/Properties/backdrop-filter)。

### 登录与来源不能随入口降级

当前 App 入口依赖固件认证后的账号和服务端白名单；普通浏览器直连不会自动获得同样的固件身份。直连面板必须先设计可验证的账号登录/接入方式，服务端继续检查白名单，不能把来自局域网、前端声明的账号或 `X-Xiaomi-Authenticated-User` 当作登录证明。

不同协议、主机或端口属于不同 origin；不得假定 App 与直连面板自动共享登录态或主题存储。Cookie 另按自身规则匹配，**不以端口隔离**，不能靠更换端口隔离插件会话，见 [RFC 6265 §8.5](https://datatracker.ietf.org/doc/html/rfc6265#section-8.5)。当前生产会话 Cookie 使用 `Secure`，因此直接改成 HTTP 或把服务绑定到 `0.0.0.0` 并不等于完成直连；不得用 `--dev` 模式代替生产登录。优先同源托管页面与 API，保留各插件独立会话；HTTPS 页面和后端连接也应匹配最终部署协议。

## 后续实现的能力适配约定

1. **完整设计先行，按能力实现差异**：以完整业务与视觉体验为产品目标；把能力选择集中在共享宿主/能力适配层。宿主标记用于导航和接入信息，不能作为认证，也不能仅按 User-Agent 或 App 名称关闭一组高级能力。
2. **区分支持、条件不足、拒绝与未知**：检测 API/样式能力、安全上下文与实际调用结果；仅在用户使用该功能时请求相应权限，不在启动时扫描并弹出全部授权。未知先记录，必要时做最小复现；不要为假定问题先写兼容分支。
3. **降级限于受影响功能**：视觉替代按页面确定；功能替代不得改变业务含义、丢任务或越过权限。无法完成同等操作时说明原因并提供可行入口，例如引导至局域网面板；不假装已经完成。
4. **随实际切片验证**：首个新前端页面验证直连与 App 的资源路径、挂载/退出、认证及所用高级能力；后续只补新增能力的验证。记录浏览器/客户端版本、协议、条件、观察结果和替代实现，不提前建立所有 Web API 的全量兼容测试项目。

新前端的双入口目标和能力适配以本文件为准；[技术栈约定](FRONTEND_STACK.md) 保留构建交付要求，[UI/UX 规范](UI_UX_DESIGN.md) 保留完整视觉与交互目标。不能以本文件为部署、扩大监听范围、安装系统依赖或修改固件的授权。
