# HANDOFF.md — 当前开发交接快照

> **维护约定**：本文档仅描述当前有效状态，按下方 5 个固定章节原地更新。任务完成后须移除过时待办，状态变化后须替换旧结论，禁止在文末追加更新日志、历史阶段记录或重复维护全仓文档导航。完整历史请查阅 Git 提交、PR 与 Issue。

## 1. 当前基线与状态

- **代码基线**：`main`（截至 PR #32 / #33 / #34 已合并）；当前特性分支 `refactor/p0-security-slimming-and-compose-trust`（PR #35）已完成 P0 安全瘦身、`dockerctl` 信任链路收敛、开发期零兼容清理、两档受控清理能力改造及全仓测试组件化瘦身与粒度细化（10 个核心 Python 测试模块、5 个前端单测文件及 `scripts/ui_smoke_walkthrough.py`）。
- **当前阶段**：P0（等待 PR #35 审阅合流及机主授权后的 RP05 全新洁净真机部署与长期自用验证，见 `docs/ROADMAP.md`）
- **基线验证边界**：
  - **RP05 实机局部验证（截至 PR #32）**：8 款插件洁净签名包部署、统一 Hub 原生入口、LAN HTTPS（`:18443`）、Docker Compose 部署与清理、下载引擎部分控制及重启恢复的局部实机验证。
  - **离线 / CI 验证（本次 PR #35 重构）**：已移除动态风险评分、持久化 root SSH 熔断、额外多因素认证（MFA）/Passkey/AAL2/Step-up 及开发期历史兼容与旧版迁移接管代码（仅保留单机主口令认证与 `lan-auth.json` 严格三键 schema）；完成 `dockerctl` 原生 Compose 已校验绝对二进制路径直调与 `miot_central` 重启显式确认；实现安装/卸载默认保留与两档可控清理（CLI `--clean-config` / `--clean-all`、API `confirmClean=true` 门禁、下载插件清理配置前与停服后双重校验受管引擎容器存在性并在检查失败时 fail-closed 返回 `409 ENGINE_CONTAINER_EXISTS` / `ENGINE_CONTAINER_CHECK_FAILED`，及前端卸载确认弹窗选项）；为 `hub/native_entry.py --withdraw` 补充开发期洁净重装选配 `--clean-security` 参数（默认仍保留安全配置；启用时在删除前预检路径并在撤下后清理 `session-signing.key` 与 `security/` 4 项状态 JSON 使旧会话失效，保留 `admin-token` 与 `tls/`，详见 `docs/DEPLOYMENT.md`）；完成全仓测试瘦身、云同步传输中退出清理并发回归补齐及前后端测试粒度细化，并通过本地单测、构建门禁及 Linux CI 验证；**瘦身后新版本尚未在 RP05 真机部署或实机验收**。

## 2. 正在推进的任务

- [ ] 审阅并合流 P0 安全瘦身、开发期零兼容清理与两档可控清理 PR #35 至 `main`。
- [ ] 在获得机主明确授权后，以开发期全新洁净安装方式将瘦身后版本部署至 RP05，完成主要使用路径的真机回归与日常自用验收。

## 3. 下一步行动

1. 审阅并合流 PR #35 至 `main`。
2. 在机主授权后，按 `docs/DEPLOYMENT.md` 中的开发期洁净重装流程在 RP05 执行部署（涉及从旧版 TOTP/Legacy 配置重装时先备份并按需执行 `hub.native_entry --withdraw --clean-security`），重点实机验证 Hub 原生入口、LAN HTTPS（`:18443`）、`dockerctl` 受管 Compose 校验/安装/部署与 `miot_central` 保护、两档清理与下载容器依赖拦截（含 `/nas/pool0` 与 Docker 资产保护）、下载与网盘/WebDAV/PC 备份核心链路，修复阻断缺陷并进入长期日常自用。
3. 待 RP05 日常自用稳定后，按 `docs/ROADMAP.md` 推进 P1（第一方插件独立原生入口兼容性与按需投影、`dockerctl` 宿主级权限模式 `root SSH` 带外授权机制），并在首个正式 Release 前恢复跨版本配置兼容策略。

## 4. 阻塞及未验证事项

- **当前阻断**：暂无（出现真实阻断时填写，解决后直接删除）。
- **待实机验证**：PR #35 全新部署至 RP05 后的认证/会话流程、受管 Compose 可信校验、`miot_central` 重启确认及前端两档清理卸载真机回归；第一方插件独立原生入口兼容性（P1 前置）、更多 Docker Compose 与下载协议场景、真实 115/阿里云盘账户、外部 WebDAV 服务端、PC 备份及手机/桌面端日常使用验收。

## 5. 关键证据与当前任务入口

> 仅记录与当前在途任务直接相关的临时入口或关键证据；任务结束后清除，不维护全仓常驻索引（全仓导航见 `README.md`）。

- 当前 P0 路线与验收标准：`docs/ROADMAP.md`
- 废弃安全机制清单与全仓底线：`docs/SECURITY_ARCHITECTURE.md`
- Docker 控制台权限与 Compose 信任规范：`adapters/dockerctl/SECURITY.md`
- 硬件实机约束沉淀目标：`docs/RUNTIME_CONSTRAINTS.md`
