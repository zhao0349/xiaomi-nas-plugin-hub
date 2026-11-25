# HANDOFF.md — 当前开发交接快照

> **维护约定**：本文档仅描述当前有效状态，按下方 5 个固定章节原地更新。任务完成后须移除过时待办，状态变化后须替换旧结论，禁止在文末追加更新日志、历史阶段记录或重复维护全仓文档导航。完整历史请查阅 Git 提交、PR 与 Issue。

## 1. 当前基线与状态

- **代码基线**：`main`（PR #35 已合并至 `a1e1d82`，完成 P0 安全瘦身、两档可控清理、测试组件化瘦身及 `dockerctl` 普通模式 Compose 信任收敛）；当前特性分支 `feat/p1-dockerctl-host-privilege` 已实现 **P1-A `dockerctl` 宿主级权限模式**。
- **当前阶段**：P0 / P1-A 并行收口与真机验收准备（见 `docs/ROADMAP.md`）。
- **基线验证边界**：
  - **RP05 实机局部验证（截至 PR #32）**：8 款插件洁净签名包部署、统一 Hub 原生入口、LAN HTTPS（`:18443`）、Docker Compose 部署与清理、下载引擎部分控制及重启恢复的局部实机验证。
  - **离线 / CI 验证（PR #35 已合并 + 本次 P1-A 分支）**：已实现 `dockerctl` 专属 `root SSH` 三态宿主级权限存储（`host-privilege.json` 0600，10 分钟单次挑战码、可选 `--ttl-hours`、`os.geteuid() == 0` CLI 门禁与 HTTP 只读/申请/撤销边界）、统一 Compose AST 分级审计与分组风险确认（`409 HOST_PRIVILEGE_CONFIRM_REQUIRED`、后台加锁前实时复核状态、`miot_central` 与 `/data/docker`/`/nas/pool0/*/bak` 规范化真实路径红线、数据池外路径不自动建目录）、三档自定义 Compose 摘要信任（`official_trusted` / `host_privileged_user_sha256` / `host_privileged_recorded_sha256`、确认前零执行冒烟及撤销即禁）与前端状态横幅/折叠控制面板/风险确认弹窗；已通过本地 Python 单测、前端 `typecheck + test:unit + build` 及构建门禁验证；**PR #35 后新版本与 P1-A 功能均尚未在 RP05 真机部署或实机验收**。

## 2. 正在推进的任务

- [ ] 审阅并合流 `feat/p1-dockerctl-host-privilege`（P1-A `dockerctl` 宿主级权限模式）PR 至 `main`。
- [ ] 在获得机主明确授权后，以开发期全新洁净安装方式将 `main` 最新版本部署至 RP05，完成 P0 主链路及 `dockerctl` 宿主级模式真机回归验收。

## 3. 下一步行动

1. 跟进 P1-A PR 的 GitHub Actions 全量 CI 与审阅合流至 `main`。
2. 在机主授权后，按 `docs/DEPLOYMENT.md` 中的开发期洁净重装流程在 RP05 执行部署（涉及旧版升级重装时先备份并按需执行 `hub.native_entry --withdraw --clean-security`），重点实机验证 Hub 原生入口、LAN HTTPS（`:18443`）、`dockerctl` 受管 Compose 三档校验与 `root SSH` 宿主级授权/撤销、两档清理与下载容器依赖拦截、下载与网盘/WebDAV/PC 备份核心链路，修复阻断缺陷并进入长期日常自用。
3. 待 RP05 日常自用稳定后，按 `docs/ROADMAP.md` 推进第一方插件独立原生入口兼容性验证与按需投影（P1 其余项），并在首个正式 Release 前恢复跨版本配置兼容策略。

## 4. 阻塞及未验证事项

- **当前阻断**：暂无（出现真实阻断时填写，解决后直接删除）。
- **待实机验证**：RP05 真机上的 P0 瘦身重装链路、`dockerctl` `root SSH` 宿主级模式完整闭环（`host-privilege approve/enable/revoke`、高权限 Compose 与自定义 Compose 引擎安装/撤销拦截、`realpath` 受保护路径防绕过）；第一方插件独立原生入口兼容性（P1）、更多 Docker Compose 与下载协议场景、真实 115/阿里云盘账户、外部 WebDAV 服务端、PC 备份及手机/桌面端日常使用验收。

## 5. 关键证据与当前任务入口

> 仅记录与当前在途任务直接相关的临时入口或关键证据；任务结束后清除，不维护全仓常驻索引（全仓导航见 `README.md`）。

- 当前阶段路线与验收标准：`docs/ROADMAP.md`
- 废弃安全机制清单与全仓底线：`docs/SECURITY_ARCHITECTURE.md`
- Docker 控制台权限与 Compose 信任规范：`adapters/dockerctl/SECURITY.md`
- 硬件实机约束沉淀目标：`docs/RUNTIME_CONSTRAINTS.md`
