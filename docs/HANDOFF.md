# HANDOFF.md — 当前开发交接快照

> **维护约定**：本文档仅描述当前有效状态，按下方 5 个固定章节原地更新。任务完成后须移除过时待办，状态变化后须替换旧结论，禁止在文末追加更新日志、历史阶段记录或重复维护全仓文档导航。完整历史请查阅 Git 提交、PR 与 Issue。

## 1. 当前基线与状态

- **代码基线**：`main` 已合入 PR #35–#38（涵盖 P0、P1-A Docker 宿主级权限、P1-B 第一方原生入口投影与插件信息弹窗，以及 P2-A 一键部署与独立信任锚、P2-B 诊断导出）；当前分支 **`feat/ui-polish-progress-and-file-browser`**（PR #39）基于最新 `main` 构建并完成全套前端体验打磨、分级目录浏览、真实后台操作进度闭环及 PC 备份诚实在研收敛。
- **当前阶段**：P0 / P1-A / P1-B / P2 均已并入 `main`，本轮交互/进度打磨离线实现全部收口；待 PR #39 审阅合流后，于 RP05 真机部署并开展全量实机与双端官方客户端验收（P1-C 业务服务降权仍等待 RP05 实机权限与 SMB 兼容性实测后再评估）。
- **基线验证边界**：
  - **RP05 实机局部验证（截至 PR #32）**：8 款插件洁净签名包部署、统一 Hub 原生入口、LAN HTTPS（`:18443`）、Docker Compose 部署与清理、下载引擎部分控制及重启恢复的局部实机验证。
  - **离线 / CI 验证（PR #35–#38 及当前 PR #39）**：
    - `P1-A / P1-B / P2-A / P2-B`：已完成各自模块离线单测、打包门禁、Lua 固件回归与锁定上游离线 E2E 验证（详见 `docs/DEPLOYMENT.md`、`docs/ROADMAP.md`）。
    - **本轮交互体验、目录浏览、后台进度与 PC 备份收敛**：
      - Hub 顶栏收敛：图标化两行主题切换（全站统一保留于 Hub 顶栏三横线 `36×36px` 溢出菜单，各独立插件顶栏不再重复挂载）、诊断导出与 LAN 登出移入菜单，修复模态复选框显示。
      - 全端一致性打磨：桌面客户端原生微应用有界纵向滚动（`useDesktopScrollViewport`）、清除冗长修饰小标题并增设独立 `.hg-status-strip` 状态栏、统一 `<HyperGlassModal>` 高斯模糊与引用计数滚动条宽度补偿零抖动锁定（`acquireModalScrollLock`）、统一 `<HyperGlassCheckbox>` 与单选样式、清除 Docker 容器页冗余 Compose 入口并对齐编排页卡片、扁平为基的克制轻拟物柔光按钮（`4%–6%` 极弱顶部柔光过渡 + 紧致短影，裸 `.hg-btn` 默认即柔光态，彻底清除过重渐变/霓虹拖影）、二阶欠阻尼弹簧物理滑块（`useSlidingThumb` + `stepSpring1D` 统一接入主题切换与全站 6 处分段控件）、Hub 首页只读官方应用状态监测（`<OfficialAppsMonitor>` 过滤未安装可选应用，正常态收敛为绿色胶囊内纯扁平 `+N` 弹窗触发器，异常态转为均匀橙红纯底+深红独立告警胶囊）。
      - 设备管家 24h 趋势图：动态 `ResizeObserver` `viewBox` + `getScreenCTM().inverse()` 准星 1:1 对齐、圆点旁自动避让浮动卡片（`.hg-chart-popover`）、静态右上角总览、桌面悬停预览/点击锁定与手机端横向触摸搓动预览/松手锁定、显式点击图表外空白处自动解散（无多余取消按钮）。
      - 单层分级 NAS/云端目录浏览器（`FolderBrowserModal`）：可点击面包屑 + 根目录自动隐藏 `↑ 上一级` + 单层直属子目录列表 + 原位新建子目录。
      - 真实后台进度与资源锁（`hub/operations.py` + 各服务独立进程闭环 + `<OperationProgressCard>`）：Docker `pull` 非 TTY CLI 管道按层完成度追踪（`已完成 n/m 层`，首层完成前保持 `indeterminate`；字节级 Docker pull 需待 RP05 实机确认 Engine API 后再演进）与 Compose 二进制字节下载进度、不可量化任务真实阶段 `indeterminate` 展示、退出重进状态恢复与 `1200ms` 轮询、选择性冲突禁用及 `409/429 activeOperation` 回传、仅起止/重算落盘（不在进度 tick 写闪存）及重启 `interrupted` 收口、Hub 资源粒度锁（清缓存与异插件部署解耦）。
      - PC 备份诚实在研收敛：移除未实装的小米桌面桥接假定与“免填”文案，保留 `pcbackup-wip-banner` 在研提示与 `/healthz`（`127.0.0.1:19303`）连通性检测，并将完整 Windows 伴侣应用列入 `docs/ROADMAP.md` 后续里程碑。
    - 上述全部新增/改动能力均经过前端 TypeScript/单测/构建、Python 后端单测、`tests/hub_bridge.cjs`、打包隔离冒烟及无头 Chromium 走查脚本离线/CI 校验；**PR #35 以来的新增版本、全部前端交互改版、后台进度链路及小米桌面/手机客户端真实宿主行为均尚未在 RP05 真机及真实官方客户端中实测验收**。

## 2. 正在推进的任务

- [ ] 审阅并合流 PR #39（UI 打磨、目录浏览器与后台进度闭环）至 `main`。
- [ ] 在获得机主明确授权后，使用 `scripts/deploy.sh` 在 RP05 执行全新洁净部署与恢复验收（含小米桌面端/手机端客户端实机滑动、图表触摸与真实后台拉取部署体验），并采集数据池文件权限/SMB 兼容性实测证据以评估 P1-C。

## 3. 下一步行动

1. 跟进 PR #39 的 CI 检查及代码审阅并合并至 `main`。
2. 在机主授权后，按 `docs/DEPLOYMENT.md` 在 RP05 先运行 `sh scripts/deploy.sh preflight` 与带外指纹校验安装（旧版本重装前先备份并按需 `--withdraw --clean-security`），逐项实机验证：独立信任锚与 `repair`、原生入口投影、诊断安全导出、桌面 `micro-app` 滚动与手机客户端图表搓动锁定、`FolderBrowserModal` 真实盘符层级浏览、Docker/qB 镜像后台拉取进度（含实机确认 `docker pull` 非 TTY 输出并评估是否切换 Docker Engine API 字节级流式进度）与断电重启中断恢复，以及 `dockerctl` 宿主级模式闭环。
3. 根据 RP05 实机证据评估 P1-C，后续按 `docs/ROADMAP.md` 独立规划 Windows PC 备份完整伴侣端开发与 P3 正式发行引导链路。

## 4. 阻塞及未验证事项

- **当前阻断**：暂无（PC 备份完整 Windows 伴侣上传引擎与构建产物明确列入 `docs/ROADMAP.md` 后续里程碑，不再在网页端假定免配对直通）。
- **待实机验证**：RP05 真机 `scripts/deploy.sh` 一键部署/修复/诊断闭环；小米官方桌面客户端（`desktop_micro_app`）与手机客户端（`mobile_app_webview`）真机滚动、弹窗模糊、24h 图表触摸搓动锁定与实机网络下的 Docker/下载引擎后台拉取进度恢复；P1-C 数据池降权与 SMB 兼容实测；真实 115/阿里云盘、外部 WebDAV 与完整 PC 备份端到端链路。

## 5. 关键证据与当前任务入口

> 仅记录与当前在途任务直接相关的临时入口或关键证据；任务结束后清除，不维护全仓常驻索引（全仓导航见 `README.md`）。

- 当前阶段路线与验收标准：`docs/ROADMAP.md`
- 部署、信任锚与诊断操作手册：`docs/DEPLOYMENT.md`
- 全仓安全共识与诊断/信任边界：`docs/SECURITY_ARCHITECTURE.md`
- 原生入口读取层与按需投影契约：`docs/NATIVE_ENTRY.md`
- 硬件实机约束沉淀目标：`docs/RUNTIME_CONSTRAINTS.md`
