# HANDOFF.md — 当前开发交接快照

> **维护约定**：本文档仅描述当前有效状态，按下方 5 个固定章节原地更新。任务完成后须移除过时待办，状态变化后须替换旧结论，禁止在文末追加更新日志、历史阶段记录或重复维护全仓文档导航。完整历史请查阅 Git 提交、PR 与 Issue。

## 1. 当前基线与状态

- **代码基线**：PR #35–#39 已合入 `main`，涵盖 P0 收敛、Docker 宿主级权限、原生入口投影、部署信任锚、诊断导出、全端 UI/后台进度/目录浏览收敛。当前分支 `feat/pcbackup-windows-companion` 在此基础上交付 **P1 阶段 PC 增量备份 Windows 本机伴侣端引擎、协议与自动化验证闭环（伴侣端正式签名发布通道与长期公钥固定待正式发布阶段补齐）**。
- **当前阶段**：按 [`docs/VALIDATION.md`](VALIDATION.md) 四级交付标准，Windows 伴侣独立便携包已在 CI 等效环境下达 **`发行产物闭环`（临时测试密钥）**、Hub Web 工作台已达 **`离线联调闭环`**，面向普通用户的正式分发与一键部署通道保持 **`WIP / 部分实现`**；下一步待机主授权后开展 RP05 真机及小米桌面/手机端、Windows 10/11 桌面交互人工验收（**`实机验收通过`**）。
- **基线验证边界**：
  - **RP05 实机局部验证（截至 PR #32）**：8 款插件洁净签名包部署、统一 Hub 原生入口、LAN HTTPS（`:18443`）、Docker Compose 部署与清理、下载引擎部分控制及重启恢复的局部实机验证。
  - **离线 / CI 验证（PR #35–#39 + PC 备份伴侣里程碑）**：
    - `P1-A / P1-B / P2-A / P2-B` 与 PR #39 UI/后台任务：已完成各自模块离线单测、打包门禁、Lua 固件回归、锁定上游离线 E2E 与无头 Chromium 全端走查（详见 [`docs/DEPLOYMENT.md`](DEPLOYMENT.md)、[`docs/ROADMAP.md`](ROADMAP.md)）。
    - **PC 备份 Windows 伴侣与 Hub 网关/UI 闭环（[`docs/PCBACKUP_COMPANION.md`](PCBACKUP_COMPANION.md)）**：
      - 彻底移除旧版 `127.0.0.1:19303` 回环伴侣服务及客户端放宽策略；改为零入站监听端口、出站 TLS 叶证书 `DER SHA-256` 握手即固定（错证零字节泄露）、Hub 网关与服务端双重 Scoped Bearer 路由白名单与设备级所属权校验。
      - 完成 `companion/pcbackup/` 核心增量引擎（Windows Current-User DPAPI 存 token、目录包含/符号链接/NTFS 联接点/系统目录隔离、默认保留普通隐藏点文件、`.del` 显式跳过、分批支持 50k 清单、`GET /api/jobs/session` 断点续传、写中变异防拼接保护、SQLite 损坏自愈）及 Tkinter 四面板 GUI + `pystray` 托盘 + CLI。
      - Hub Web `PcBackupWorkbench` 升级为配对串生成与 TLS 指纹展示、已配对设备与本机已授权目录管理、`sourceId` 绑定任务向导、阶段/跳过明细及恢复指引，并保持诚实 L5 测试版提示（`pcbackup-wip-banner`）。
      - 新增锁定依赖的 Windows `PyInstaller --onedir + ZIP` 打包/P-256 验真脚本（标明 `authenticodeSigned: false`）与 GitHub Actions `windows-companion-e2e` 真实 `.exe` 自动化验收作业。
    - **实机边界声明**：PR #35–#39 改动及本次 PC 备份完整 Windows 伴侣链路均尚未在真实 RP05 真机、真实小米官方客户端及真实 Windows 10/11 桌面环境中手工实测验收。

## 2. 正在推进的任务

- [ ] 在获得机主明确授权后，于 RP05 真机部署新版本并执行 L6 联合验收（含小米桌面/手机端、Docker/下载后台进度恢复、PC 备份真机配对与 Windows 10/11 桌面托盘/SmartScreen 实测），同时采集数据池权限/SMB 兼容性实测证据以评估 P1-C。
- [ ] **伴侣端正式签名发布通道**：由机主离线持有长期 ECDSA P-256 发行私钥（不使用 CI 临时测试密钥），通过正式 GitHub Release 发布签名便携包，将长期公钥 SHA-256 指纹固化至发行说明及 `verify_pcbackup_companion.py --public-key-sha256` 检查，并向 NAS `<plugin data>/companion/companion-release.json`（可通过 `--companion-release-manifest` / `COMPANION_RELEASE_MANIFEST` 指定）投递已签名发行清单。

## 3. 下一步行动

1. 完成当前分支 CI（`ubuntu-latest` 与 `windows-latest` 双平台作业）与 PR 合入评审。
2. 在机主授权后按 [`docs/DEPLOYMENT.md`](DEPLOYMENT.md) 部署至 RP05 实机，逐项验收：信任锚与 `repair`、原生入口投影、诊断导出、桌面/手机客户端交互、`FolderBrowserModal`、`dockerctl` 宿主模式及 `pcbackup` 真机 TLS `:18443` 配对与大文件断点恢复。
3. 补齐伴侣端正式签名发布通道（托管机主长期 P-256 私钥、正式 GitHub Release 分发、固化长期公钥指纹并接入 NAS `<plugin data>/companion/companion-release.json`）。
4. 依据 RP05 实机数据池属主与 SMB 兼容证据评估 P1-C，后续按 [`docs/ROADMAP.md`](ROADMAP.md) 推进 P3 正式发行与文档/合规收尾。

## 4. 阻塞及未验证事项

- **当前阻断**：暂无。
- **待实机验证**：RP05 真机 `scripts/deploy.sh` 一键部署/修复/诊断；小米桌面客户端（`desktop_micro_app`）与手机客户端（`mobile_app_webview`）实机行为；P1-C 数据池降权与 SMB 兼容实测；真实 115/阿里云盘与外部 WebDAV 服务端链路；RP05 真机 `:18443` 下 PC 备份伴侣传输恢复与 Windows 10/11 桌面交互、开机自启与 SmartScreen 实测。

## 5. 关键证据与当前任务入口

> 仅记录与当前在途任务直接相关的临时入口或关键证据；任务结束后清除，不维护全仓常驻索引（全仓导航见 `README.md`）。

- PC 备份 Windows 伴侣专项设计与验收标准：[`docs/PCBACKUP_COMPANION.md`](PCBACKUP_COMPANION.md)
- 当前阶段路线与验收标准：[`docs/ROADMAP.md`](ROADMAP.md)
- 部署、信任锚与诊断操作手册：[`docs/DEPLOYMENT.md`](DEPLOYMENT.md)
- 全仓安全共识与诊断/信任边界：[`docs/SECURITY_ARCHITECTURE.md`](SECURITY_ARCHITECTURE.md)
- 硬件实机约束沉淀目标：[`docs/RUNTIME_CONSTRAINTS.md`](RUNTIME_CONSTRAINTS.md)
