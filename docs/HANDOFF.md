# HANDOFF.md — 当前开发交接快照

> **维护约定**：本文档仅描述当前有效状态，按下方 5 个固定章节原地更新。任务完成后须移除过时待办，状态变化后须替换旧结论，禁止在文末追加更新日志、历史阶段记录或重复维护全仓文档导航。完整历史请查阅 Git 提交、PR 与 Issue。

## 1. 当前基线与状态
- **代码基线**：`main`（截至 PR #32，2026-11-23 已合并）
- **当前阶段**：P0（规范重置、安全瘦身与 RP05 真机部署验证，见 `docs/ROADMAP.md`）
- **基线验证边界**：RP05 已完成 8 款插件洁净签名包部署、统一 Hub 原生入口、LAN HTTPS（`:18443`）、Docker Compose 部署与清理、下载引擎部分控制及重启恢复的局部实机验证。

## 2. 正在推进的任务
- [ ] 完成 `AGENTS.md`、`docs/SECURITY_ARCHITECTURE.md`、`README.md`、`docs/ROADMAP.md` 与本文件落盘。
- [ ] 同步修正 `docs/ARCHITECTURE.md`、`docs/DEPLOYMENT.md`、`docs/VALIDATION.md` 中落后于 PR #32 的旧状态与失效门禁。

## 3. 下一步行动
1. 按 `docs/SECURITY_ARCHITECTURE.md` §3 清理代码、配置与测试中的已废弃机制（动态风险评分、TOTP、Passkey 占位、复杂 Step-up、持久化 root SSH 熔断）。
2. 在 RP05 上完成新版本部署与主要使用路径验证，修复阻断缺陷并进入长期日常自用。

## 4. 阻塞及未验证事项
- **当前阻断**：暂无（出现真实阻断时填写，解决后直接删除）。
- **待实机验证**：第一方插件独立原生入口兼容性（P1 前置）、更多 Docker Compose 与下载协议场景、真实 115/阿里云盘账户、外部 WebDAV 服务端、PC 备份及手机/桌面端日常使用验收。

## 5. 关键证据与当前任务入口
> 仅记录与当前在途任务直接相关的临时入口或关键证据；任务结束后清除，不维护全仓常驻索引（全仓导航见 `README.md`）。

- 当前 P0 路线与验收标准：`docs/ROADMAP.md`
- 废弃安全机制清单：`docs/SECURITY_ARCHITECTURE.md` §3
- 硬件实机约束沉淀目标：`docs/RUNTIME_CONSTRAINTS.md`