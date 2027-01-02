# 前端技术栈与前后端协同约定

本项目前端统一采用 **React + TypeScript + Vite + 自研 HyperGlass 样式与 SVG 底座**，同时面向局域网浏览器直连、Windows 桌面客户端内嵌与手机 App WebView 三类场景，按宿主实际能力分通道适配（宿主机壳限制见 [`RUNTIME_CONSTRAINTS.md`](RUNTIME_CONSTRAINTS.md)，整体界面设计见 [`UI_UX_DESIGN.md`](UI_UX_DESIGN.md)）。

## 1. 技术选型与分层架构

| 分层 | 选定方案 | 设计目的 |
| :--- | :--- | :--- |
| **1. 视觉规范与图标底座** | 原生 CSS Custom Properties + 自绘双层 SVG | 定义浅色/深色主题（`Auto / Light / Dark`）、磨砂面板表面（`--surface-glass-1~3`、`--surface-recessed`）、圆角阶梯与动画缓动。底座与前端框架解耦，也用于 `Motrix` 等外部主题桥接（`xiaomi-theme.css`）。 |
| **2. 组件层与业务视图** | React + TypeScript + Vite | 所有自研界面共用同一套声明式组件体系，不同时维护原生命令式 JS 与 React 两套组件库；复杂异步与表单交互通过组件状态与 TS 联合类型严格约束。 |
| **3. 构建与生产交付** | 按插件独立静态构建 + Python / Nginx 同源托管 | Node.js、npm 与 Vite 只留在开发机和 CI 构建阶段；每个插件输出自包含静态包（HTML / CSS / JS），确保单插件可独立升级回退，NAS 运行时不依赖 Node.js。 |

### 共享原语库（`frontend/src/`）
共享组件只在已有真实页面消费时提取，不提前造空壳抽象：

1. **主题、导航与弹窗**：
   - `ThemeProvider` / `ThemeSwitch` + `<head>` 外置脚本 `theme-init.js`：控制 `自动跟随 / 浅色 / 深色`，通过同源 `localStorage` 键 `xiaomi_nas_ui_theme` 持久化并同步 `<meta name="theme-color">`。
   - `SegmentedControl`：行内分段控制器，用于列表筛选、趋势指标切换及备份方向等短选项。
   - `ModalStack`：三段式模态弹窗与焦点栈管理，固定顶栏 `[✕]`、中部独立滚动、底栏唯一操作区；支持多层嵌套，`Tab` 焦点锁在顶层，按 `Esc` 或点遮罩一次只关闭顶层并把焦点送回原触发按钮。
   - `NotificationCenterProvider` / `NotificationBell` / `ToastBanner`：跨 Hub、设备管家与全部独立工作台共享的集中式通知中心与全局底部 Toast 组件，统一对接 Hub 后端 `/api/notifications` 完成列表展示、`BroadcastChannel` 跨标签页消除同步与会话绑定型下载/导出任务上报；NVR 失效录像清理、Docker 后台操作及受管下载引擎部署等服务端后台长任务则改由插件后端通过私有本机 Unix Socket 直推 Hub 并自行续租，前端不再代报或维持其心跳（进行中任务禁止清除，终态保留 24 小时并防复活持久化，`ToastBanner` 提供 5 秒自动消失与点击即关提示，且统一挂载在 `.hg-app-shell` 下、桌面有界滚动容器（`.hg-desktop-scrollport`）之外）。
   - 基础控件：带异步锁定与旋转指示的状态按钮（`Button`）、语义徽标（`Badge`）与双层纯矢量图标（`HyperGlassIcon`）。
2. **监控与图表**：
   - `ProgressBar`：严格区分容量占用（A）、任务完成度（B，分离 `100% · 正在确认` 与 `已完成`）与 UPS 300s 复核倒计时（C）。
   - `InteractiveChart`：24 小时历史趋势交互图，桌面支持悬停读数，触屏支持横向滑动预览与松手锁定（保留 `touch-action: pan-y`），后台 2 秒轮询刷新时不冲掉用户当前选中的采样点。
3. **跨端选择与目录浏览**：
   - `MobilePickerSheet` 与 `WheelPicker`：共享的移动端底部抽屉壳与原生 `scroll-snap` 平滑滚轮原语，统一提供带高斯模糊的遮罩、无边框纯文字「取消 / 标题 / 确定」顶栏、完整入场与退场动画、背景滚动锁定以及防抖滚轮轨道；`AdaptivePicker`、`TimePicker` 与 NVR 数字滚轮均基于这套原语实现。
   - `AdaptivePicker`：桌面端渲染为支持键盘导航的锚定浮层，移动端通过 `MobilePickerSheet` 渲染为平滑滚轮抽屉（类别 II）或双行说明列表抽屉（类别 III）。它是唯一的下拉选择实现，业务代码不得直接使用原生 `<select>`。触发器通过 `--picker-trigger-surface`、`--picker-control-border` 与 `--picker-trigger-shadow` 与所在表面形成层级区分：玻璃面板或弹窗内退回凹槽底、细微描边且无阴影，内凹容器或画布上采用扁平抬升底、淡边框与单层轻短影（不叠加按钮式高光渐变或顶部内描边）；悬停时描边柔和提蓝，展开与键盘聚焦时切换为主题蓝。自定义选择器触发器（如 NVR 时区与滚轮入口）也统一复用 `.hg-picker-trigger`，不混用 `.hg-btn` 按钮样式，业务代码不应各自硬编码背景色。
   - `HyperGlassNumberInput` / `HyperGlassTextarea` / `HyperGlassCheckbox` / `HyperGlassRadio`：分别替代原生数字框、多行文本框、普通复选框（拨动开关 `role="switch"` 除外）和单选框，提供单位后缀、`- / +` 步进钮、代码等宽显示及统一的聚焦与热区样式（见 [`UI_UX_DESIGN.md`](UI_UX_DESIGN.md) §2.3、§2.5）。`tests/test_frontend_build_gate.py` 会扫描 `frontend/src` 下的 `.tsx` 文件，拦截上述五类原生控件。
   - `TimePicker`：专用于 24 小时时间输入，默认精确到分，传入 `showSeconds` 后精确到秒，传入 `allowEndOfDay` 后支持结束时间 `24:00`（选到 24 时自动锁定分钟为 `00`）。桌面端保留分段键盘输入和时钟按钮，点击时钟按钮打开带下方「取消 / 确定」按钮的毛玻璃分列滚轮浮层；手机端则呈现整块可点按钮，点击后直接弹出统一底部多列滚轮，滑动并点击「确定」后写入新值。
   - `FolderBrowserModal`：嵌套在父表单之上的单层分级目录浏览器，支持单层退出不丢失父表单已填内容。
4. **跨端智能下载**：
   - `nasDownload.ts`：统一识别 `lan_browser`、`mobile_app_webview`（Android `normal_download`）与 `desktop_micro_app`（Windows `get_pool_info` + `microApp.dispatch`）三类下载通道；局域网浏览器下载诊断 ZIP 时，由已登录的面板取得文件后交给浏览器保存，避免系统下载器需另行验证自签证书；NVR 录像仍走流式直链，抓拍可使用本地 `Blob`，小米客户端则仅在校验原生桥接就绪后按需调用服务端暂存接口并拉起客户端原生下载队列，同时严格阻止回退到失效的直链导航（由 Hub 诊断导出与 NVR 录像/抓拍共用）。

## 2. 关键工程纪律与构建门禁

1. **区分两条前端交付路径，确保路径与斜杠解析稳定**：
   - **社区插件市场（`hub/web/`）**：`hub/server.py` 从 `hub/web/` 读取 `index.html`，按每次请求动态注入 `__CSRF_TOKEN__` 与 `__SESSION_TOKEN__`。
   - **业务插件包（`adapters/<id>/ui/`）**：构建产出进各自 `ui/` 目录；离线目录打包生成 `.bundle.zip`，公开发行和手动安装均使用 `.mihub` 容器（第一方发行包内含 `package.sig`，开发者模式另支持安装未签名包）。每款插件自带全部前端静态资源，互不交叉引用。
   - **无尾斜杠规范化重定向**：访问 `/plugin/<uid>/<plugin>`（无末尾 `/`）时，由后端规范重定向至 `/plugin/<uid>/<plugin>/`（保留查询参数），避免 `./theme-init.js`、静态资源与相对 API 请求偏移到上一级路径。
   - **Vite `base: "./"` 与接口 URL**：`base: "./"` 只改写构建出的静态资源引用，**不会改写代码里的 `fetch(...)` 路径**；业务接口统一通过相对前缀工具或 `api/...` 相对路径构造。
2. **首屏零闪烁与严格 CSP 对齐**：
   - 服务端启用严格 `Content-Security-Policy`（`script-src 'self'; style-src 'self'`），禁止页面内联脚本；因此主题预初始化逻辑放进外部 `./theme-init.js` 在首次绘制前同步执行。
   - 注入了令牌的 `index.html` 响应始终带 `Cache-Control: no-store`；各插件只共享 `xiaomi_nas_ui_theme`，会话与 CSRF 令牌按入口独立签发校验。
3. **固定构建环境与质量门禁**：
   - `.nvmrc` 与 `package-lock.json` 共同锁定 Node 与前端依赖版本；根目录 `eslint.config.mjs` 通过 ESLint 9 与 `eslint-plugin-react-hooks` 覆盖 `frontend/src`、`adapters/*/frontend`、`demo/src`、`demo/tests`、`vite.config.mts` 及构建/测试脚本（同时保持 `adapters/*/ui` 构建产物排除），本地运行 `npm run lint`（`eslint . --max-warnings=0`）即可复现 CI 静态检查。
   - `tsconfig.json`、`frontend/scripts/run-unit-tests.mjs` 与 `frontend/scripts/check-prohibited-aria-labels.mjs` 同步覆盖 `frontend/src` 与插件就近前端源根 `adapters/*/frontend`；`demo/` 仍由 `npm run test:demo` 与 `demo/tsconfig.json` 独立校验。
   - **前端入口、产物与资源指纹统一合同（`vite.config.mts`）**：
     - Hub 市场入口固定为 `frontend/src/main.tsx`，产出 `hub/web/assets/hub-store.js`、`hub/web/styles.css`（共享底座样式 + Hub 专用样式）与 `hub/web/assets/react.LICENSE.txt`，并对 `hub/web/index.html`（`theme-init.js`、`navigation.js`、`app.js`、`assets/hub-store.js`、`styles.css`、`icon.png`）与 `hub/web/webapp-shell.html`（`theme-init.js`、`styles.css`、`webapp-shell.css`、`webapp-shell.js`）写入 `?v=<sha256[:16]>` 资源指纹。
     - 11 款插件现行入口位于 `frontend/src/devicemanager-main.tsx` 及 `frontend/src/entries/<id>-main.tsx`，独立产出 `adapters/<id>/ui/assets/<id>.js`、按需代码拆分块 `adapters/<id>/ui/assets/chunks/*.js`、`styles.css`（仅共享底座 + 该插件自身导入样式）、`theme-init.js`、品牌图标（`icon.svg` 或 `motrix` 的 `icon.png`）与 `assets/react.LICENSE.txt`，并同步更新 `adapters/<id>/ui/index.html` 中的 `?v=<sha256[:16]>` 资源指纹。
     - 后续插件前端按阶段迁入 `adapters/<id>/frontend/` 时，构建入口统一迁至 `adapters/<id>/frontend/main.tsx` 并在同一次变更中移除旧 `frontend/src/...` 入口（双入口并存会触发构建失败），`adapters/<id>/ui/` 的产物布局、独立性与 HTML 资源指纹合同保持不变。
   - `tests/test_frontend_build_gate.py` 会依次执行 `npm run lint`、`npm run test:unit` 与 `npm run build`（内含 TypeScript 类型检查），并校验仓内构建产物与源码保持一致；`tests/test_frontend_entry_contract.py` 持续校验各插件入口唯一性、实际解析路径与当前合法源根一致及 13 份 HTML 资源指纹一致性，并通过小型合成源根验收 `adapters/<id>/frontend/main.tsx` 的构建产物、资源指纹及在线/离线 Demo 合同。
   - Vite 构建目标固定为 `build.target: "es2020"`；按 `CSS.supports()` / 能力检测和运行通道适配特性。
4. **高频轮询请求防乱序**：
   - 设备管家 `2s` 实时快照（`/api/live`）与 `15s` 详情轮询（`/api/details`）分别维护递增请求序号（Request Sequence ID），只丢弃各通道内已被新请求超越的旧回包，不用易受 NTP 校时回拨影响的墙上时钟（`sampledAtMs`）做丢包依据。
5. **插件完全独立、禁止跨插件导航栏**：
   - 各第一方插件在构建产物、界面、会话与路由上互不包含、互不依赖。
   - 访问层级支持从「小米官方市场 / 局域网面板 → 社区插件市场 → 各插件」逐级进入，也支持通过按需原生投影（`xmhub<id>`）直接从客户端桌面直开；各插件内部除了「返回插件市场」入口（桌面原生微应用模式下隐藏），不得放置切换其他插件的顶栏选项卡。
6. **多端样式与组件生命周期边界**：
   - 自定义单/复选及输入框时须核对宿主装饰并排除原生外观残留；移动端 Flex/Grid 长文件名或容器名位置需加 `minmax(0, 1fr)` / `min-width: 0` 防止撑破横向视口；桌面内联挂载切换视图或卸载组件时须完整清理定时器与事件监听。

## 3. 前后端与 CI/CD 协同规则

- 修改业务接口时按真实响应状态同步调整前后端，高影响操作确认契约遵循 [`SECURITY_ARCHITECTURE.md`](SECURITY_ARCHITECTURE.md)。
- 涉及前端代码和构建产物的改动由 Linux CI 执行前端构建、无头 Chromium 多环境走查（`scripts/ui_smoke_walkthrough.py --strict`）及包完整性验证（`scripts/verify_release.py`）。纯文档改动的检查范围见[验收规范](VALIDATION.md)。

### 演示站同步与复查清单

在线演示站与离线单文件体验包（`demo/`）定位于实时更新、长期维护（由 [`.github/workflows/deploy-demo-pages.yml`](../.github/workflows/deploy-demo-pages.yml) 在 PR 阶段校验并在合入 `main` 后自动发布）。虽然大多数常规组件与内联逻辑修改会自动带入演示站，但涉及到样式入口、静态资源、接口契约与外链跳转的深层改动无法仅靠自动构建闭环。凡涉及 `frontend/` 或前端所消费接口契约的 PR，合并前须在同一次 PR 内完成以下同步复查，避免长期积压后再集中补修：

1. **新增样式表与静态资源**：新增独立 `.css`（尤其仅由插件市场引入的样式文件）须同步在 `demo/src/main.tsx` 导入；新增图标或静态图片须同步核对 `demo/src/shims/demoAssets.ts` 与 `resolveDemoImageDataUrl` 映射，确认在线站（`demo/dist/site/`）与离线单文件包（`demo/dist/offline/index.html` 及 `xiaomi-nas-plugin-hub-demo-offline.zip`）均无样式丢失或裂图。后续插件前端迁至 `adapters/<id>/frontend/` 后，同步更新 `demo/src/DemoApp.tsx` 与 `demo/src/main.tsx` 的导入路径即可；`demo/scripts/build-demo.mjs` 中 `navigation` / `webApps` / `nvrPlayer` / `nvrAudioDecoder` 的 mock shim 仅对前端源目录范围（`frontend/src`、`adapters/*/frontend`、`demo/`）生效，`*.svg?inline` 则在 Demo 打包内通用按 `dataurl` 内联处理。
2. **接口契约、字段与元数据**：前端新增或变更的 API 路由、返回字段、错误状态、版本号与原生入口键（`xmhub<id>`），须同步更新 `demo/src/mocks/` 中对应的内存 Mock，并补充或更新 `demo/tests/demoRuntime.test.ts` 的回归校验。
3. **外链、下载与新窗口跳转**：新增或改动的 `<a href>`、文件下载、`window.open`、自定义 URI 协议或局域网端口跳转，须逐项确认在 GitHub Pages 在线站与本地 `file://` 离线体验包中的可达性——公开可达资源（如仓库地址、真实已发布附件、`data:` / `blob:` 导出）保持直达；依赖真实 NAS 本地端口、容器服务、宿主机协议或模拟账号的入口须在 `demo/src/runtime/installDemoRuntime.ts` 中合理拦截，提供清晰说明或站内模拟预览，避免 404 与超时死链。
4. **隔离底线与本地验证**：演示逻辑、Mock 数据与提示文案须严格留在 `demo/` 内，严禁引入正式产物（`hub/web/`、`adapters/*/ui/`）。命中上述任意一项时，合并前运行 `npm run lint && npm run typecheck:demo && npm run build:demo && npm run test:demo`，并在浏览器中核验受影响的在线与离线交互。
