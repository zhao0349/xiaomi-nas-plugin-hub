# HANDOFF.md — 当前开发交接快照

> **维护约定**：本文档仅描述当前有效状态，按下方 5 个固定章节原地更新。任务完成后须移除过时待办，状态变化后须替换旧结论，禁止在文末追加更新日志、历史阶段记录或重复维护全仓文档导航。完整历史请查阅 Git 提交、PR 与 Issue。

## 1. 当前基线与状态

- **代码基线**：`main` 已合入 PR #35（`a1e1d82`，P0 安全瘦身、两档清理与测试瘦身）与 PR #36（`677ae28`，P1-A `dockerctl` 宿主级权限模式）；当前特性分支 `feat/p1-native-entry-projection-and-plugin-info`（PR #37，基于 `main`）已实现 **P1-B 第一方插件按需原生入口投影与类安卓插件信息弹窗**。
- **当前阶段**：P0 / P1-A / P1-B 收口与 RP05 真机验收准备（见 `docs/ROADMAP.md`；P1-C 业务服务降权暂缓离线修改，等待 RP05 实机权限与 SMB 兼容性实测后再决定）。
- **基线验证边界**：
  - **RP05 实机局部验证（截至 PR #32）**：8 款插件洁净签名包部署、统一 Hub 原生入口、LAN HTTPS（`:18443`）、Docker Compose 部署与清理、下载引擎部分控制及重启恢复的局部实机验证。
  - **离线 / CI 验证（截至 PR #37 / P1-B）**：
    - `P1-A`（已并入 `main`）：`dockerctl` `root SSH` 三态宿主级权限存储、Compose AST 分级审计与分组风险确认、`miot_central` 与 `/data/docker`/`/nas/pool0/*/bak` 真实路径红线、三档自定义 Compose 摘要信任。
    - `P1-B`（当前 PR #37）：第一方插件固定前缀按需原生入口投影（`xmhub_<id>`、`native-projections.json`、`native-read.lua` 故障降级、Nginx 静态匹配与 `native-page.cgi` 未固定拒止、开机恢复图标与投影同步）、已安装受管卡片 `···` 菜单与类安卓折叠存储划分弹窗（`插件本体` / `用户数据（配置与状态）` / `缓存` + `清理缓存`、`qbittorrent`/`motrix` 受管引擎容器提示、严格排除 `/nas/pool0` 与用户自建容器）、外部插件只读「插件信息」入口、桌面 `micro-app` 直开隐藏返回按钮以及 `hub.cli projection` / `hub.cli info`。
    - 已通过本地 Python 单测、Lua 固件模拟测试、前端 `typecheck + test:unit + build` 及 GitHub Actions CI 验证；**PR #35、PR #36（P1-A）与 PR #37（P1-B）均尚未在 RP05 真机部署或实机验收**。

## 2. 正在推进的任务

- [ ] 审阅并合流 `feat/p1-native-entry-projection-and-plugin-info`（P1-B）PR #37 至 `main`。
- [ ] 在获得机主明确授权后，以开发期全新洁净安装方式将 `main` 最新版本部署至 RP05，完成 P0、P1-A 与 P1-B 真机回归验收，并采集数据池文件权限/SMB 兼容性实测证据以评估 P1-C。

## 3. 下一步行动

1. 跟进 PR #37 的 GitHub Actions 全量 CI 与审阅合流至 `main`。
2. 在机主授权后，按 `docs/DEPLOYMENT.md` 中的开发期洁净重装流程在 RP05 执行部署（涉及旧版升级重装时先备份并按需执行 `hub.native_entry --withdraw --clean-security`），重点实机验证：Hub 原生入口、`xmhub_<id>` 固定/取消固定与桌面 `micro-app` / 手机 WebView 直开、官方目录刷新共存、类安卓存储划分与缓存清理、LAN HTTPS（`:18443`）、`dockerctl` 受管 Compose 三档校验与 `root SSH` 宿主级授权/撤销，以及两档清理与下载容器依赖拦截。
3. 结合 RP05 真机实测的 SMB 与官方应用文件属主表现推进 P1 其余项，并在首个正式 Release 前恢复跨版本配置兼容策略。

## 4. 阻塞及未验证事项

- **当前阻断**：暂无（出现真实阻断时填写，解决后直接删除）。
- **待实机验证**：RP05 真机上的 P0 瘦身重装链路；P1-A `dockerctl` `root SSH` 宿主级模式闭环；P1-B `xmhub_<id>` 原生投影与官方 `plugincenter` 刷新共存、桌面 `micro-app` 与手机端直开导航、真实插件存储占用统计与缓存清理；P1-C 降权前的数据池权限与 SMB / 小米原厂 App 兼容实测；真实 115/阿里云盘、外部 WebDAV 与 PC 备份全量场景。

## 5. 关键证据与当前任务入口

> 仅记录与当前在途任务直接相关的临时入口或关键证据；任务结束后清除，不维护全仓常驻索引（全仓导航见 `README.md`）。

- 当前阶段路线与验收标准：`docs/ROADMAP.md`
- 原生入口读取层与按需投影契约：`docs/NATIVE_ENTRY.md`
- 卡片交互与插件信息弹窗规范：`docs/UI_UX_DESIGN.md`
- Docker 控制台权限与 Compose 信任规范：`adapters/dockerctl/SECURITY.md`
- 硬件实机约束沉淀目标：`docs/RUNTIME_CONSTRAINTS.md`
