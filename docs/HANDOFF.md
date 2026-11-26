# HANDOFF.md — 当前开发交接快照

> **维护约定**：本文档仅描述当前有效状态，按下方 5 个固定章节原地更新。任务完成后须移除过时待办，状态变化后须替换旧结论，禁止在文末追加更新日志、历史阶段记录或重复维护全仓文档导航。完整历史请查阅 Git 提交、PR 与 Issue。

## 1. 当前基线与状态

- **代码基线**：`main` 已合入 PR #35（P0）、PR #36（`677ae28`，P1-A `dockerctl` 宿主级权限）与 PR #37（`d0c4f09`，P1-B 第一方按需原生入口投影与插件信息弹窗）；当前基于最新 `main` 的 PR #38（`feat/p2-deploy-trust-anchor-and-diagnostics`）已实现 **P2-A（一键部署/升级/修复/撤下、只读预检与独立信任锚）+ P2-B（CLI 与 Hub 面板统一白名单诊断导出）**。
- **当前阶段**：P0 / P1-A / P1-B 已并入 `main`，P2 离线实现收口；待 PR #38 审阅合流后于 RP05 执行真机部署与全量实机验收（P1-C 业务服务降权暂缓离线修改，等待 RP05 实机权限与 SMB 兼容性实测后再评估）。
- **基线验证边界**：
  - **RP05 实机局部验证（截至 PR #32）**：8 款插件洁净签名包部署、统一 Hub 原生入口、LAN HTTPS（`:18443`）、Docker Compose 部署与清理、下载引擎部分控制及重启恢复的局部实机验证。
  - **离线 / CI 验证（PR #35–#38）**：
    - `P1-A / P1-B`（已并入 `main`）：`dockerctl` 宿主级模式与 AST 审计、第一方插件 `xmhub_<id>` 按需原生入口投影与升级/恢复同步、受管与外部插件信息弹窗、私有目录占用统计与缓存清理（下载引擎容器按名称与归属标签识别）、桌面 `micro-app` 直开无返回键适配。
    - `P2-A`（当前 PR #38）：`hub/deploy.py` + `scripts/deploy.sh`（`preflight / install / upgrade / repair / uninstall`、`--dry-run`、`--json`、`--root` 自动隔离与防符号链接越界、部署锁与事务回滚）及独立持久化信任锚 `/data/plugin/plugin-hub/trusted-repository-public.pem`（首次带外校验、无 TOFU 绕过、复用锚点与 `--rotate-trust-anchor` 显式轮换）。
    - `P2-B`（当前 PR #38）：统一只读 `hub/diagnostics.py`、`hub.cli diagnostics` 与 `GET /api/diagnostics`（默认关日志、允许字段白名单、受管 unit 限定日志脱敏与丢弃、`512 KiB` 全局上限）、Hub 顶栏「诊断导出」纯文本预览与同快照本地下载弹窗。
    - 上述能力均通过本地单测/前端构建门禁与 GitHub Actions CI（含四种界面的浏览器走查与锁定上游离线 E2E）验证；四种 `DEV_TYPE` 的固件行为仍待在 RP05 上运行 `tests/native_entry_firmware.lua` 核验，**PR #35 以来所有新增版本、P1-A、P1-B 与 P2-A/P2-B 均尚未在 RP05 真机部署或实机验收**，且官方 Release 前独立引导安装分发渠道留待 P3 公开发布前交付。

## 2. 正在推进的任务

- [ ] 审阅并合流 PR #38（P2-A + P2-B）至 `main`。
- [ ] 在获得机主明确授权后，使用 `scripts/deploy.sh` 在 RP05 执行全新洁净部署与恢复验收（P0、P1-A、P1-B、P2-A/P2-B），并采集数据池文件权限/SMB 兼容性实测证据以评估 P1-C。

## 3. 下一步行动

1. 跟进 PR #38 审阅及合流至 `main`。
2. 在机主授权后，按 `docs/DEPLOYMENT.md` 在 RP05 先运行 `sh scripts/deploy.sh preflight` 与带外指纹校验安装（旧版本重装前先备份并按需 `--withdraw --clean-security`），逐项实机验证：独立信任锚固定与 `repair`、Hub 及 `xmhub_<id>` 原生入口直开、官方目录刷新共存、`plugin/info` 存储划分与缓存清理、`diagnostics` 真机安全导出与 `journalctl` 脱敏、LAN HTTPS（`:18443`）与 `dockerctl` 宿主级权限闭环。
3. 依据 RP05 实测 SMB/文件权限行为评估 P1-C，并在 P3 首个正式 Release 前补齐独立预置指纹引导分发路径与跨版本配置兼容策略。

## 4. 阻塞及未验证事项

- **当前阻断**：暂无（出现真实阻断时填写，解决后直接删除）。
- **待实机验证**：RP05 真机上的 `scripts/deploy.sh` 一键部署/升级/修复/信任锚固定闭环与真实 `journalctl` 白名单诊断日志脱敏效果；P0 瘦身重装链路；P1-A `dockerctl` `root SSH` 宿主级模式；P1-B `xmhub_<id>` 原生投影与桌面 `micro-app`/手机 WebView 导航兼容性；P1-C 降权前的数据池权限与 SMB/小米原厂 App 兼容实测；真实 115/阿里云盘、外部 WebDAV 与 PC 备份全量场景。

## 5. 关键证据与当前任务入口

> 仅记录与当前在途任务直接相关的临时入口或关键证据；任务结束后清除，不维护全仓常驻索引（全仓导航见 `README.md`）。

- 当前阶段路线与验收标准：`docs/ROADMAP.md`
- 部署、信任锚与诊断操作手册：`docs/DEPLOYMENT.md`
- 全仓安全共识与诊断/信任边界：`docs/SECURITY_ARCHITECTURE.md`
- 原生入口读取层与按需投影契约：`docs/NATIVE_ENTRY.md`
- 硬件实机约束沉淀目标：`docs/RUNTIME_CONSTRAINTS.md`
