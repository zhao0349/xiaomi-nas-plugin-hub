# M5 前端工程技术栈与前后端协同开发约定（React + TypeScript + Vite + HyperGlass 基座）

运行边界以 [开发与运行环境限制](RUNTIME_CONSTRAINTS.md) 为准。旧前端实机运行验证已结束，不再修补；后续重写面向局域网直连与小米 App 内嵌，共享完整业务与视觉设计，再按实际不可用能力逐项降级。直连入口的 IP/主机名、端口和 HTTP/可信 HTTPS 按需求确定；本文件不表示直连面板或新前端已实现。

## 背景与目标

随着 M5 阶段视觉与交互设计规范（#12 / `docs/UI_UX_DESIGN.md`）的定稿，项目即将从设计阶段进入工程实现阶段。由于 M5 涵盖了高标准的可访问性交互（如三段式嵌套弹窗栈与单层 `Esc` 返回、焦点自动恢复、PC 锚定浮层与移动端 5 行透镜滚轮/双行抽屉、设备管家 2 秒轮询与 24h 触控趋势图）以及复杂的多状态业务流转（如 115 / 阿里云盘的 App ID 先验后存、双等级退出确认与账号数据隔离、WebDAV 跨连接路径重置等），在正式编写业务代码前，确立统一的前端技术栈、交付路径边界及前后端/CI 协同演进约定。

---

## 1. 核心技术选型：分层解耦、按插件独立构建与统一声明式组件模型

采用 **「框架无关的 HyperGlass CSS/SVG 视觉底座 + 统一的 React + TypeScript + Vite 声明式组件体系 + 按插件自包含静态产物交付」** 架构：

| 架构分层 | 选定技术栈 | 职责边界与核心理由 |
| :--- | :--- | :--- |
| **1. 视觉契约与图标层**<br>*(Framework-Agnostic Base)* | **原生 CSS Custom Properties + 自绘双层纯矢量 SVG** | 统一定义浅色/深色双主题（`Auto / Light / Dark`）对比度 Token、四层材质（`--surface-glass-1~3`、`--surface-recessed`）、连续曲率圆角阶梯与弹簧阻尼曲线。**与具体前端框架解耦**：既作为自研 React 组件的样式底座，也可独立用于外部插件（如 `Motrix` 的 `xiaomi-theme.css`）的主题桥接。 |
| **2. 共享交互原语与自研业务视图层**<br>*(Unified Declarative UI)* | **React + TypeScript + Vite** | 凡由本仓库自研或重塑的界面，**统一采用同一种声明式组件模型（React + TS），绝不同时维护“原生命令式 JS”与“React”两套组件库**。借助组件状态管理父子嵌套弹窗与轮询期间的图表选点/焦点保持，借助 TypeScript 判别联合类型约束复杂异步状态机。 |
| **3. 构建与生产交付层**<br>*(Self-Contained Static Artifact Delivery)* | **Vite 按插件独立静态构建 + Python / Nginx 同源托管** | Node.js、TypeScript 与 Vite **仅存在于开发环境与 CI 构建流水线**。每个插件构建输出各自独立、自包含的全部静态资源（HTML / CSS / JS），确保单个插件可独立安装、升级和回退；**NAS 运行时保持零 Node.js 依赖**。 |

### 共享交互原语库（HyperGlass Primitives）与按消费阶段落地原则
所有共享原语在源码层统一维护，但**严格遵循“随首个实际消费页面按需落地（Just-in-Time Delivery）”原则**，避免在尚无消费页面的批次中提前堆砌未验证的空转代码：

1. **M5a 落地原语（由社区插件中心 `hub/web/` 率先消费验证）**：
   - **`ThemeProvider` & `ThemeSwitch` + 外置首屏同步脚本 `theme-init.js`**：三态主题（跟随系统 / 浅色 / 深色）、同源 `localStorage`（`xiaomi_nas_ui_theme`）持久化与 `<meta name="theme-color">` 同步。
   - **`SegmentedControl`（§2.2 类别 I 行内分段控制器）**：用于插件中心分类筛选（后续复用于 qB 任务状态四态筛选、设备管家趋势指标切换与 WebDAV 备份方向）。
   - **`ModalStack`（§3.3 三段式弹窗与焦点栈管理器）**：固定顶栏 `[✕]` + 中部独立滚动（含渐隐阴影与背景滚动锁定）+ 底栏唯一操作栏；底层状态结构从一开始即按**多层栈（Stack）**实现，确保 `Tab` 焦点锁定在顶层弹窗内、按 `Esc` 或点遮罩**一次仅弹出顶层一层**、关闭后将键盘焦点（Focus）精准恢复至触发控件（M5a 在插件中心卸载确认框上完成单层键盘闭环与多层栈单测验证，M5c 在 WebDAV 目录选择器上完成父子双层联调）。
   - **基础原语**：状态驱动按钮（`Button`，含异步进行中锁定态）、语义徽标（`Badge`）与双层纯矢量 SVG 图标组件（`HyperGlassIcon`）。
2. **M5b 落地原语（由设备管家 `adapters/devicemanager/ui/` 首次消费验证）**：
   - **`ProgressBar`**：严格区分三类进度条语义（A. 容量负载阈值变色 / B. 任务完成度区分 `100% · 正在确认` 与 `已完成` / C. UPS 300s 告警倒计时）。
   - **`InteractiveChart`（24h 历史趋势交互图）**：支持桌面端悬停十字准星与移动端触控点按固定读数（保留 `touch-action: pan-y`），并在 2 秒高频轮询刷新时显式保持用户已选中的采样点与焦点状态。
3. **M5c 落地原语（由 `dockerctl` / `webdav` / 云盘等业务插件首次消费验证）**：
   - **`AdaptivePicker`（§3.2 跨端类别 II / III 选择器）**：桌面端渲染为支持方向键与边界自动翻转的锚定浮层（Popover）；移动端渲染为**底部 5 行视口滚轮抽屉（类别 II，支持惯性滚动与直点可见行吸附）**或**底部双行说明列表抽屉（类别 III，主行名称 + 副行后果/完整 URL）**，统一遵循顶栏「取消 / 标题 / 确定」单按钮栏原则。

---

## 2. 关键工程纪律与质量门禁

1. **区分 Hub 服务目录与插件包（`.bundle.zip`）的两条交付路径，覆盖无尾斜杠入口重定向与同源 API 路径解析**：
   - **Hub 交付路径（`hub/web/`）**：插件中心入口由 `hub/server.py` 直接从 `WEB_DIR`（`hub/web/`）读取 `index.html` 并按请求动态注入 `__CSRF_TOKEN__` 与 `__SESSION_TOKEN__`。仅通过插件目录验签（`verify_release.py`）并不能证明 Hub 页面已交付；M5a 必须验证 Vite 构建产物写入 `hub/web/`（并随 `_deploy_hub_restore_runtime` 同步），且实际加载编译后的 JS/CSS、拉取 `api/catalog` 并完成隔离环境下的 CSRF 写请求。
   - **无尾斜杠入口规范化重定向（Trailing-Slash Canonical Redirect）**：当前 Nginx 模板（如 `adapters/hub-store/xiaomi-plugin-hub.conf` 与 `adapters/devicemanager/xiaomi-device-manager.conf`）对 `/plugin/<uid>/pluginhub` 使用内部 `rewrite ... last` 转到 `index.html`，浏览器地址栏仍停留在无尾斜杠的 `.../pluginhub`，会导致 `./theme-init.js`、Vite 的 `./assets/...` 和相对请求 `api/catalog` 错误解析到上一级目录 `/plugin/<uid>/`。因此，**将无尾斜杠入口（`/plugin/<uid>/<plugin>$`）规范化重定向至同一用户前缀下的带尾斜杠路径（`/plugin/<uid>/<plugin>/`，保留查询参数 `$is_args$args`）**，并在 M5a 验收中直接从无尾斜杠地址打开生产页面，确认脚本、样式和目录请求均正确落在插件前缀下。
   - **插件包交付路径（`adapters/<id>/ui/`）**：各业务插件（如 M5b 的 `devicemanager`）构建产物输出至对应 `ui/` 目录，由 `scripts/build_catalog.py` 随包打入 `.bundle.zip`，确保每个插件包携带自身引用的全部静态资源闭包，支持独立安装、升级与回退。
   - **静态资源 `base: "./"` vs 运行时 API 路径解析**：Vite 的 `base: "./"` 仅处理构建期静态资源引用，**不会重写业务代码中的 `fetch(...)` URL**（若写成 `fetch("/api/...")` 仍会错误请求站点根路径 `/`）。所有前端请求必须统一通过相对当前插件前缀的 URL 解析器或相对路径 `api/...` 发起。
2. **首屏零闪烁主题初始化与严格 CSP（`script-src self`）对齐**：
   - `hub/server.py` 与 `devicemanager` 均启用了严格的 `Content-Security-Policy`（`script-src self; style-src self`），会直接拦截 `<head>` 中的内联 `<script>`。
   - 因此，首屏主题判定逻辑通过入口 `<head>` 加载**同源外部同步小脚本（如 `<script src="./theme-init.js"></script>`）**，在首次绘制前读取 `localStorage`（`xiaomi_nas_ui_theme`）及系统 `prefers-color-scheme` 并设置根节点主题属性，随后由 React `ThemeProvider` 无缝接管。
   - 注入令牌的 `index.html` 继续按请求动态生成并保持 `Cache-Control: no-store`；跨插件仅共享 `localStorage` 中的主题偏好，会话 Cookie 与 CSRF 令牌严格由各自插件入口独立签发与管理。
3. **显式类型检查门禁、构建环境锁定与渐进增强兼容性**：
   - **锁定构建环境与独立类型检查**：固定 Node.js 版本并提交锁文件（`package-lock.json`）。Vite 仅负责转译 TypeScript 语法而不执行类型检查；必须将独立的 `tsc --noEmit` 与 `vite build` 一并纳入本地构建脚本与 CI 硬门禁，配合判别联合类型（Discriminated Unions）与穷尽检查（`assertNever`）阻断状态分支遗漏。
   - **语法目标与模块基线**：显式设置 `build.target: "es2020"` 约束语法降级输出（注：`es2020` 仅约束 JS 语法，`base: "./"` 生产包仍依赖客户端 WebView 的原生 ES Module 加载能力；目标客户端 WebView 的具体内核版本与实测表现留待真机验收记录）。
   - **完整设计与按能力降级**：以完整材质与交互为目标，按 `CSS.supports()` / API 检测、安全上下文、权限及实际宿主表现选择实现。小米 App 的模糊效果支持情况尚未验证；不能按 App 身份直接关闭，也不预先规定缺失时必须替换为半透明或纯色块。替代视觉随消费页面确定，保留可读性和操作含义，具体约定见 [运行环境限制](RUNTIME_CONSTRAINTS.md)。
4. **高频轮询的按通道请求序号防乱序与交互状态保持**：
   - 设备管家后端的 `sampledAtMs` 由墙上时钟（`wall_clock`）生成，系统 NTP 校时回拨后新样本的 `sampledAtMs` 可能变小；若按时间戳单调性过滤会导致校时后界面停留在旧读数。
   - 因此，在设备管家（M5b）2 秒实时轮询（`/api/live`）与 15 秒详情轮询（`/api/details`）中，**两路轮询分别独立维护递增的请求序号（Request Sequence ID），仅丢弃各自通道内已被更新请求取代的旧响应**；`sampledAtMs` 仅用于展示采样时间与关联图表选点。轮询更新仅替换采样数据，完整保留用户当前在 24h 趋势图上的选点读数与页面焦点位置。
5. **插件间严格独立与固定三级导航层级**：
   - 启动与返回路径固定为 **`小米官方插件市场 / 局域网面板 → 本仓库社区插件市场 (hub/web/) → 各独立插件`**。
   - 各个第一方插件（`devicemanager`、`dockerctl`、`pcbackup`、`webdav`、`qbittorrent`、`motrix`、`115sync`、`aliyundrivesync`）在页面视图、静态产物与会话边界上互不包含、互不影响、互不依赖。
   - **严禁将多个插件合并进同一个顶栏选项卡或跨插件切换栏中**；每个插件界面除提供统一的「返回插件市场」上一层按钮外，不得渲染指向其他插件的跳转按钮、横向切换标签或跨插件依赖（除非某插件本身的设计定位即为另一插件的附属扩展，当前仓库不存在此类情况）。

---

## 3. 前后端与 CI/CD 协同演进约定

1. **后端功能与接口协同演进**：
   - 当前仓库后端尚未冻结。对于 M5 交互规范所要求的后端能力——特别是 `docs/HANDOFF.md` 中明确的 **115 / 阿里云盘账号任务隔离、默认暂停保存断点退出 vs 清理退出并汇总已完成数据路径、候选 App ID 先验证后落盘**——在对应插件批次中前后端同步改造联调，前端严格依据服务端确认结果展示最终状态。
2. **CI/CD 与自动化测试同步演进**：
   - 在 `.github/workflows/ci.yml` 中固定 Node.js 版本并新增前端工程构建与类型检查步骤（`npm ci && npm run typecheck && npm run build`）。
   - 现有测试随架构升级同步演进，验证重点覆盖：**从无尾斜杠及带尾斜杠的用户前缀路由打开生产构建产物、Token 注入与 `no-store` 头、脚本/样式/API 均落在插件前缀下、CSRF 写操作拦截与放行、CSP 合规性、插件包静态资源自包含签名校验（`verify_release.py`）以及核心状态机逻辑**。

---

## 4. 分阶段推进路线（Roadmap within M5）

1. **M5a · 前端工程基座与社区插件中心（`hub/web/`）全链路贯通切片**：
   - 建立前端工程配置（锁定 Node 版本与 `package-lock.json`，配置 `tsc --noEmit` + Vite 构建输出至 `hub/web/`）、`HyperGlass` CSS 变量体系（完整材质目标与按能力选择的替代实现）、同源外置 `theme-init.js`、双层 SVG 图标集，以及插件中心实际消费的原语（`ThemeSwitch`、`SegmentedControl`、`ModalStack`）。首个页面切片同时核对局域网浏览器与 App 宿主的资源、路由和实际消费能力，不延续旧前端修补。
   - 修正无尾斜杠入口重定向（保留查询参数），完成 `hub/web/` 重塑（5 态插件卡片、版本行升级绑定、单行官方应用归属条、卸载二次确认三段式弹窗），在生产页面验证键盘打开确认框、`Tab` 焦点锁定顶层、`Esc` 单层退出与焦点恢复，并从无尾斜杠地址打开生产页面验证脚本、样式和目录请求均落在插件前缀下且完成隔离环境 CSRF 写请求。
2. **M5b · 设备管家（`adapters/devicemanager/ui/`）与独立插件包资源闭包验证**：
   - 落地 `ProgressBar` 与 `InteractiveChart` 原语，完成设备管家重塑（分层级采样/缓存时间标注、UPS 三维正交状态解耦与异常动态置顶面板、6 宫格实时遥测卡片、24h 历史趋势桌面悬停+手机点按固定读数、live/details 双通道独立请求序号防乱序与选点保持），并验证独立插件 `.bundle.zip` 包内的静态资源自包含构建、签名与恢复闭环。
3. **M5c · 各业务插件前后端协同重塑**：
   - 落地 `AdaptivePicker`（PC 锚定浮层 + 移动端滚轮/双行抽屉）与嵌套目录选择子弹窗，依次推进 `dockerctl`、`pcbackup`、`webdav`、`qbittorrent`、`115sync`、`aliyundrivesync` 与 `motrix` 的界面升级及后端接口配合（含云盘账号生命周期、断点保留、账号隔离与 App ID 验证联调）。
