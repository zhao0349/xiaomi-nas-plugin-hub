# 前端工程技术栈与前后端协同开发约定（React + TypeScript + Vite + HyperGlass 基座）

运行边界以 [开发与运行环境限制](RUNTIME_CONSTRAINTS.md) 为准。旧前端修复已停止；现行前端体系（HyperGlass UI + 8 款第一方插件独立静态闭包）已随 PR #30–#32 落地并面向局域网浏览器直连与小米 App 内嵌，共享完整业务与视觉设计，按宿主能力逐项适配。当前阶段安排见 [项目路线图](ROADMAP.md)。

## 背景与目标

围绕统一视觉与交互设计规范（`docs/UI_UX_DESIGN.md`），本项目涵盖高标准可访问性交互（三段式嵌套弹窗栈与单层 `Esc` 返回、焦点自动恢复、PC 锚定浮层与移动端 5 行透镜滚轮/双行抽屉、设备管家 2 秒轮询与 24h 触控趋势图）以及多状态业务流转（115 / 阿里云盘 App ID 先验后存、双等级退出确认与账号数据隔离、WebDAV 跨连接路径重置等）。本文件确立长期有效的前端技术栈、交付路径边界及前后端/CI 协同约定。

---

## 1. 核心技术选型：分层解耦、按插件独立构建与统一声明式组件模型

采用 **「框架无关的 HyperGlass CSS/SVG 视觉底座 + 统一的 React + TypeScript + Vite 声明式组件体系 + 按插件自包含静态产物交付」** 架构：

| 架构分层 | 选定技术栈 | 职责边界与核心理由 |
| :--- | :--- | :--- |
| **1. 视觉契约与图标层**<br>*(Framework-Agnostic Base)* | **原生 CSS Custom Properties + 自绘双层纯矢量 SVG** | 统一定义浅色/深色双主题（`Auto / Light / Dark`）对比度 Token、四层材质（`--surface-glass-1~3`、`--surface-recessed`）、连续曲率圆角阶梯与弹簧阻尼曲线。**与具体前端框架解耦**：既作为自研 React 组件的样式底座，也可独立用于外部插件（如 `Motrix` 的 `xiaomi-theme.css`）的主题桥接。 |
| **2. 共享交互原语与自研业务视图层**<br>*(Unified Declarative UI)* | **React + TypeScript + Vite** | 凡由本仓库自研或重塑的界面，**统一采用同一种声明式组件模型（React + TS），绝不同时维护“原生命令式 JS”与“React”两套组件库**。借助组件状态管理父子嵌套弹窗与轮询期间的图表选点/焦点保持，借助 TypeScript 判别联合类型约束复杂异步状态机。 |
| **3. 构建与生产交付层**<br>*(Self-Contained Static Artifact Delivery)* | **Vite 按插件独立静态构建 + Python / Nginx 同源托管** | Node.js、TypeScript 与 Vite **仅存在于开发环境与 CI 构建流水线**。每个插件构建输出各自独立、自包含的全部静态资源（HTML / CSS / JS），确保单个插件可独立安装、升级和回退；**NAS 运行时保持零 Node.js 依赖**。 |

### 共享交互原语库（HyperGlass Primitives）

所有共享原语在 `frontend/src/` 下统一维护，坚持“按真实消费场景演进、不提前堆砌无消费页面的空转抽象”原则：

1. **基础与导航原语**：
   - **`ThemeProvider` & `ThemeSwitch` + 外置首屏同步脚本 `theme-init.js`**：三态主题（跟随系统 / 浅色 / 深色）、同源 `localStorage`（`xiaomi_nas_ui_theme`）持久化与 `<meta name="theme-color">` 同步。
   - **`SegmentedControl`（类别 I 行内分段控制器）**：用于分类筛选、任务状态筛选、趋势指标切换与备份方向切换。
   - **`ModalStack`（三段式弹窗与焦点栈管理器）**：固定顶栏 `[✕]` + 中部独立滚动（含渐隐阴影与背景滚动锁定）+ 底栏唯一操作栏；按多层栈实现，确保 `Tab` 焦点锁定顶层、按 `Esc` 或点遮罩一次仅关闭顶层一层、关闭后精准恢复焦点。
   - **原子控件**：状态驱动按钮（`Button`，含异步进行中锁定态）、语义徽标（`Badge`）与双层纯矢量 SVG 图标组件（`HyperGlassIcon`）。
2. **监控与遥测原语**：
   - **`ProgressBar`**：严格区分三类进度条语义（A. 容量负载阈值变色 / B. 任务完成度区分 `100% · 正在确认` 与 `已完成` / C. UPS 300s 告警倒计时）。
   - **`InteractiveChart`（24h 历史趋势交互图）**：支持桌面端悬停十字准星与移动端触控点按固定读数（保留 `touch-action: pan-y`），并在 2 秒高频轮询刷新时显式保持用户已选中的采样点与焦点状态。
3. **跨端选择与目录原语**：
   - **`AdaptivePicker`（跨端类别 II / III 选择器）**：桌面端渲染为支持方向键与边界自动翻转的锚定浮层（Popover）；移动端渲染为底部 5 行视口滚轮抽屉（类别 II）或底部双行说明列表抽屉（类别 III），统一遵循顶栏「取消 / 标题 / 确定」单按钮栏原则。
   - **`FolderBrowserModal`**：支持嵌套于父级任务弹窗之上，单层返回并恢复触发按钮焦点。

---

## 2. 关键工程纪律与质量门禁

1. **区分 Hub 服务目录与插件包（`.bundle.zip`）的两条交付路径，覆盖无尾斜杠入口重定向与同源 API 路径解析**：
   - **Hub 交付路径（`hub/web/`）**：插件中心入口由 `hub/server.py` 直接从 `WEB_DIR`（`hub/web/`）读取 `index.html` 并按请求动态注入 `__CSRF_TOKEN__` 与 `__SESSION_TOKEN__`。Vite 构建产物写入 `hub/web/` 并随恢复运行时同步。
   - **无尾斜杠入口规范化重定向（Trailing-Slash Canonical Redirect）**：无尾斜杠入口（`/plugin/<uid>/<plugin>$`）须规范化重定向至带尾斜杠路径（`/plugin/<uid>/<plugin>/`，保留查询参数），避免 `./theme-init.js`、`./assets/...` 与相对 API 请求解析到上一级目录。
   - **插件包交付路径（`adapters/<id>/ui/`）**：各业务插件构建产物输出至对应 `ui/` 目录，由 `scripts/build_catalog.py` 随包打入 `.bundle.zip`，确保每个插件包携带自身引用的全部静态资源闭包，支持独立安装、升级与回退。
   - **静态资源 `base: "./"` vs 运行时 API 路径解析**：Vite 的 `base: "./"` 仅处理构建期静态资源引用，**不会重写业务代码中的 `fetch(...)` URL**。所有前端请求统一通过相对当前插件前缀的 URL 解析器或相对路径 `api/...` 发起。
2. **首屏零闪烁主题初始化与严格 CSP（`script-src 'self'`）对齐**：
   - `hub/server.py` 与各插件服务启用严格 `Content-Security-Policy`（`script-src 'self'; style-src 'self'`），拦截 `<head>` 内联 `<script>`。
   - 首屏主题判定通过 `<head>` 加载同源外部同步脚本 `./theme-init.js`，在首次绘制前读取 `localStorage`（`xiaomi_nas_ui_theme`）及系统 `prefers-color-scheme` 并设置根节点主题属性，随后由 React `ThemeProvider` 接管。
   - 注入令牌的 `index.html` 按请求动态生成并保持 `Cache-Control: no-store`；跨插件仅共享主题偏好，会话 Cookie 与 CSRF 令牌由各自插件入口独立签发与管理。
3. **显式类型检查门禁、构建环境锁定与渐进增强兼容性**：
   - 固定 Node.js 版本并提交 `package-lock.json`；将 `npm run typecheck`（`tsc --noEmit`）、`npm run test:unit` 与 `npm run build` 及产物一致性测试（`tests/test_frontend_build_gate.py`）纳入本地与 CI 硬门禁。
   - 显式设置 `build.target: "es2020"` 约束语法降级输出。
   - 以完整材质与交互为目标，按 `CSS.supports()` / API 检测、安全上下文、权限及实际宿主表现选择实现，具体约定见 [运行环境限制](RUNTIME_CONSTRAINTS.md)。
4. **高频轮询的按通道请求序号防乱序与交互状态保持**：
   - 设备管家 2 秒实时轮询（`/api/live`）与 15 秒详情轮询（`/api/details`）分别独立维护递增请求序号（Request Sequence ID），仅丢弃各自通道内已被更新请求取代的旧响应，不依赖易受 NTP 校时回拨影响的墙上时钟 `sampledAtMs` 过滤。轮询更新完整保留用户在 24h 趋势图上的选点读数与页面焦点位置。
5. **插件间严格独立与导航层级边界**：
   - 各个第一方插件（`devicemanager`、`dockerctl`、`pcbackup`、`webdav`、`qbittorrent`、`motrix`、`115sync`、`aliyundrivesync`）在页面视图、静态产物与会话边界上互不包含、互不影响、互不依赖。
   - 当前导航基线为 **小米官方插件市场 / 局域网面板 → 本项目插件市场（`hub/web/`）→ 各独立插件**（P1 在完成 RP05 兼容验证后支持按需直接投影至官方应用列表）。
   - **严禁将多个插件合并进同一个顶栏选项卡或跨插件切换栏中**；每个插件界面除提供统一的「返回插件市场」入口外，不得渲染指向其他插件的跳转按钮或跨插件依赖。
6. **跨端布局、自定义控件与内联生命周期通用约定**：
   - **自定义控件核对宿主原生装饰**：封装表单或输入控件时，须核对目标浏览器的原生装饰与交互行为，避免原生外观与自定义实现重复呈现。
   - **窄屏防隐式最小尺寸撑宽**：Grid / Flex 容器的默认最小内容尺寸可能导致长文本、路径或容器名撑宽移动端视口；按实际布局需要合理使用 `minmax(0, 1fr)`、`min-width: 0` 等方式约束溢出。
   - **内联组件生命周期清理**：内联挂载组件须在挂载成功后再切换宿主视图；返回或卸载时必须显式清理定时器与事件监听，避免后台泄漏。

---

## 3. 前后端与 CI/CD 协同约定

1. **前后端接口契约同步**：
   - 8 款第一方插件的前后端实现与独立打包接线已在 PR #30–#32 落地。后续功能演进与缺陷修复按契约同步更新前后端，前端严格依据服务端确认结果展示最终状态（高影响操作确认契约见 [全仓安全共识](SECURITY_ARCHITECTURE.md)）。
2. **CI/CD 与自动化测试门禁**：
   - `.github/workflows/ci.yml` 固定 Node.js 版本并执行 `npm ci && npm run typecheck && npm run test:unit && npm run build` 与 `tests/test_frontend_build_gate.py` 产物一致性校验。
   - 验证重点覆盖：无尾斜杠/带尾斜杠前缀路由、Token 注入与 `no-store` 头、脚本/样式/API 路径解析、CSRF 校验、CSP 合规性、插件包静态资源自包含签名校验（`scripts/verify_release.py`）以及核心纯函数状态机。

---

## 4. 历史实施背景（M5 已完成）

早期规划的 M5a（前端工程基座与 `hub/web/` 插件中心）、M5b（`devicemanager` 监控工作台与独立包资源闭包）及 M5c（其余 7 款业务插件工作台、共享原语与第一方后端接线）均已在 PR #24–#32 完成交付。后续阶段计划（P0–P3）统一以 [项目路线图](ROADMAP.md) 为准。
