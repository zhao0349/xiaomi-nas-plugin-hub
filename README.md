# Xiaomi NAS Plugin Hub

面向已获取 root 权限的小米 NAS，提供稳定、易用的第一方插件管理与运行环境，并以长期可靠自用和便捷的一键部署为主要目标。

> **声明与当前状态**：本项目为非小米官方社区项目，与小米及所参考的上游项目不存在官方隶属或背书关系。项目目前处于私有开发阶段，优先满足开发者本人长期真机自用，再逐步完善面向普通用户的一键部署、维护与使用体验。当前仅维护仓内第一方适配插件；开放第三方生态与扩展规范属于远期愿景，不纳入近期交付范围。

## 当前进展与验证基线

截至 **PR #32（2026-11-23 合并）** 与 **PR #33 / #34（2026-11-24 合并）**，项目已完成核心底座、首批 8 款第一方插件及现行 P0 规范体系构建；在 `refactor/p0-security-slimming-and-compose-trust` 分支上已进一步完成 P0 安全瘦身与 `dockerctl` 信任链路收敛，当前实机与离线验证严格区分如下：

- **已完成局部 RP05 实机验证（截至 PR #32 基线）**：8 款第一方插件洁净签名包部署、统一 Hub 原生网关接入、独立 LAN HTTPS 面板（`:18443`）、Docker Compose 实际部署与清理验证、下载引擎部分真实下载与控制操作验证、重启自动恢复。
- **已完成离线 / CI 验证（P0 收口重构）**：清理动态风险评分、持久化 root SSH 熔断、额外多因素认证（MFA）/Passkey/AAL2/Step-up 及开发期历史兼容迁移层（仅保留单机主口令认证）；收敛 `dockerctl` Compose 二进制全链路信任并强制 `miot_central` 重启显式确认；实现 CLI 与前端卸载弹窗两档可控清理（默认保留配置与用户数据）（上述改动尚待机主授权后于 RP05 真机部署验证）。
- **待推进与待实机补充验证**：在 RP05 上部署并回归验证 P0 瘦身后新版本、长期真机日常自用、第一方插件独立原生入口兼容性验证与按需投影（P1）、`dockerctl` P1 宿主级 `root SSH` 带外授权、更多 Docker Compose 配置与下载协议场景验证、真实云盘账户 / 外部 WebDAV 服务端 / PC 备份及部分客户端场景验证，以及面向普通用户的一键部署与维护工具。

详细阶段安排见 [`docs/ROADMAP.md`](docs/ROADMAP.md)，最新交接与状态见 [`docs/HANDOFF.md`](docs/HANDOFF.md)。

## 包含的第一方插件与核心组件

### 核心运行时组件
- **`hub-store`**（`adapters/hub-store/`）：插件管理界面与宿主原生网关接入（Nginx/FCGI/Lua 与 systemd 服务）。
- **`hub-restore`**（`adapters/hub-restore/`）：开机自愈与系统更新后受管状态恢复脚本、定时任务与服务。

### 第一方业务插件（共 8 款）
各业务插件彼此独立维护 UI、数据与权限边界，后端默认通过独立 Unix Socket 通信：

| 插件目录 | 功能定位 |
| :--- | :--- |
| `adapters/devicemanager/` | 设备管家（系统监控、硬件状态与 UPS 辅助管理） |
| `adapters/dockerctl/` | Docker 容器与 Compose 编排管理 |
| `adapters/qbittorrent/` | qBittorrent 下载管理 |
| `adapters/motrix/` | Motrix 下载管理与代理适配 |
| `adapters/115sync/` | 115 网盘同步 |
| `adapters/aliyundrivesync/` | 阿里云盘同步 |
| `adapters/webdav/` | WebDAV 远程文件传输与同步 |
| `adapters/pcbackup/` | PC 备份服务与伴侣端适配 |

## 仓库结构与模块职责

```text
.
├── hub/                # 核心管理与运行底座：安装器、清单、注册表、签名验签、原生入口、网关与共享服务实现
│   ├── services/       # 业务插件后端核心服务实现（与各 adapters/ 适配层配合运行）
│   └── web/            # 插件市场前端构建产物与静态资源
├── adapters/           # 核心适配（hub-store / hub-restore）及 8 款第一方插件打包目录（spec/service/conf/runtime/ui）
├── frontend/           # React + TypeScript + Vite 前端源码（Hub 市场与各插件独立工作台入口）
├── companion/          # 独立桌面伴侣客户端源码（如 companion/pcbackup/ Windows 增量备份伴侣，零入站端口且不依赖 Hub 运行时）
├── scripts/            # 发行目录构建（build_catalog.py）、伴侣打包验真、发布校验（verify_release.py）与可视化巡检脚本
├── tests/              # 自动化单元测试、集成测试与前端构建门禁
└── docs/               # 现行专项规范、路线图与交接文档
```

## 文档导航

> **阅读建议**：首次接触仓库可通过本节定位相关模块与文档；处理具体任务时仅按需查阅直接相关材料，不必通读整个仓库。涉及 AI 开发行为约束，以 [`AGENTS.md`](AGENTS.md) 为最高优先级。

### 1. 总纲与项目路线
- [`AGENTS.md`](AGENTS.md)（入口引导：[`agent.md`](agent.md)）：Coding Agent 全局行为总纲、定位边界与协作原则。
- [`docs/ROADMAP.md`](docs/ROADMAP.md)：当前 P0–P3 阶段目标、优先级与明确非目标。
- [`docs/HANDOFF.md`](docs/HANDOFF.md)：当前阶段开发交接与待办状态。

### 2. 现行技术与专项规范
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)：模块职责、生命周期与核心接口架构。
- [`docs/SECURITY_ARCHITECTURE.md`](docs/SECURITY_ARCHITECTURE.md)：全仓安全共识、底线边界与已废弃机制清单。
- [`docs/RUNTIME_CONSTRAINTS.md`](docs/RUNTIME_CONSTRAINTS.md)：小米 NAS 固件特性、存储池权限及实机运行时约束。
- [`docs/NATIVE_ENTRY.md`](docs/NATIVE_ENTRY.md)：小米官方客户端原生入口适配说明。
- [`docs/FRONTEND_STACK.md`](docs/FRONTEND_STACK.md) / [`docs/UI_UX_DESIGN.md`](docs/UI_UX_DESIGN.md)：前端技术栈、构建规范与界面交互设计。
- [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) / [`docs/UPSTREAMS.md`](docs/UPSTREAMS.md)：八款插件的签名打包、部署与恢复，以及图标和 rclone 的来源与许可。[历史参考仓库与素材记录](upstreams.lock.json)
- [`docs/VALIDATION.md`](docs/VALIDATION.md)：测试策略、构建门禁与验收方式。

### 3. 插件专项文档
- [`adapters/devicemanager/DESIGN.md`](adapters/devicemanager/DESIGN.md)：设备管家（`devicemanager`）持久化边界、采样语义、UPS 保护策略与接口职责。
- [`adapters/dockerctl/SECURITY.md`](adapters/dockerctl/SECURITY.md)：Docker 控制台（`dockerctl`）双模式权限模型、`miot_central` 保护边界与 Compose 二进制可信校验规范。
- [`docs/PCBACKUP_COMPANION.md`](docs/PCBACKUP_COMPANION.md)：PC 增量备份（`pcbackup`）独立 Windows 伴侣架构、TLS 指纹固定配对、便携包 P-256 验真与恢复指南。
- 其余各插件的专属打包配置位于对应 `adapters/<plugin>/` 目录下；各插件专项文档仅约束对应插件自身，不外溢至全仓。

### 4. 历史验收与审计记录（已归档于 Git 历史，零规范约束力）
早期阶段验收报告与审计文档已从当前工作区清理（不再以现行文件存在于 `docs/`），重要运行事实已沉淀至 [`docs/RUNTIME_CONSTRAINTS.md`](docs/RUNTIME_CONSTRAINTS.md)（含历史原始证据的固定提交链接）及各现行专项规范；仍需考证完整现场时可按固定提交查阅 Git 历史，但**不得将其中的旧门禁、旧风控或过时设计当作现行开发标准**。

## 部署、开发与贡献

- 首次安装时，机主在 NAS 的交互式 SSH 终端运行 `install` 并设置局域网管理密码。随后在同一局域网打开 `https://<NAS-IP>:18443`，用机主账号 ID 和密码登录，在插件卡片上点「安装插件」。登录后可从右上角菜单进入「重置密码」。[部署命令与环境要求](docs/DEPLOYMENT.md#部署前检查)
- 当前卸载行为以现有安装器及 [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) 为准；更完整的可控卸载、可选配置清理与资源归属能力规划在 [`docs/ROADMAP.md`](docs/ROADMAP.md) P2 阶段落地，并始终遵循用户数据保留原则。
- 本地前后端开发、测试运行与发布校验流程见 [`docs/VALIDATION.md`](docs/VALIDATION.md) 与 [`CONTRIBUTING.md`](CONTRIBUTING.md)。
- Windows 本地开发环境默认优先使用 PowerShell 7（`pwsh`）。

## 致谢

本项目在探索小米 NAS 插件体系的过程中，得益于社区先行者的开源实践，谨向以下项目与作者致谢：

- **[lvmaple/minas_plugin](https://github.com/lvmaple/minas_plugin)**（作者：[lvmaple](https://github.com/lvmaple)）：开源分享了 `sysmon`、`dockerctl`、`pcbackup`、`motrix` 等实用插件，为本项目在系统监控、容器管理、备份下载以及插件部署与持久化设计上提供了重要启发；同时也感谢作者在授权边界与致谢方式上的坦诚沟通。
- **[nijez/xiaomi-nas-plugin-market](https://github.com/nijez/xiaomi-nas-plugin-market)**（作者：[nijez](https://github.com/nijez)）：分享了小米 NAS 社区插件市场的先行探索，为本项目在插件目录结构、`bundle-v1` 清单格式及安装流程设计上提供了宝贵参考。

早期原型阶段曾通过适配器打包配置引用上述仓库的部分脚本与界面文件；随着架构演进，目前的插件市场与八款第一方插件前后端均已在本仓独立实现，当前源码树与发行包不再直接包含上述仓库的源码。随包分发的 `rclone` 程序以及 qBittorrent、Motrix 应用图标均取自各自官方项目，完整素材来源、历史参考记录与许可说明见 [`docs/UPSTREAMS.md`](docs/UPSTREAMS.md)。
