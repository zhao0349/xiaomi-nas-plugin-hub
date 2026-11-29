# Xiaomi NAS Plugin Hub

面向已获取 root 权限的小米 NAS，提供一套稳定、独立、支持一键部署的第一方插件中心与运行环境，兼顾开发者长期真机自用与极简运维。

> **声明与当前状态**：本项目为社区非官方工具，与小米及所参考的上游仓库无官方隶属或背书关系。项目目前处于正式公开发布前的私有开发阶段，优先保证开发者本人真机日常稳定可用，再完善面向普通用户的打包分发与维护体验；当前只维护仓内这 8 款第一方插件，暂不做第三方插件生态或任意侧载。

## 当前进展与验证基线

截至目前（主干已合入至 PR #59），Hub 底座、8 款第一方插件、原生入口按需投影、PC 备份 Windows 便携伴侣、`deploy.sh` 部署与两档受控清理、白名单诊断导出及局域网口令登录均已完成编码与自动化回归。按实机与离线状态严格区分如下：

- **RP05 真机已验（固件 `1.0.9.464`，2026-11-28）**：8 款插件签名部署、开机/重启自动恢复、`:18443` 面板登录与诊断导出；Windows 官方市场直开、新固定桌面图标首击打开及官方应用（百度网盘/迅雷）状态观测；设备管家 SMART / 24h 曲线 / 短时断电计时及 Windows 同窗只读监测；`dockerctl` 卷网管理与宿主级授权申请/撤销；Motrix 与 qBittorrent 实际下载；WebDAV 实际上传下载与 SMB 读回；PC 备份搭配 CI 测试密钥便携包完成增量同步与断点续传。另在固件 `1.0.10.499` 上核实了数据池目录属主规律与 OTA 后 Cronie `HOME=/` 启动行为（详见 [`docs/RUNTIME_CONSTRAINTS.md`](docs/RUNTIME_CONSTRAINTS.md)）。
- **最近合入但尚未重新打正式包上机核对的改动（PR #55–#59，已过本地单测与 CI）**：自绘 256×256 PNG 图标与独立目录构建、安装期设密与面板重置密码（取代旧 Token 登录）、`/etc/cron.d/xiaomi-plugin-hub-restore` 增加 `HOME=/`、WebDAV `rclone` 随包合规声明、以及下载器新文件匹配机主 UID/GID。
- **待实机与发布前补齐事项**：用新版签名目录升级部署至 RP05 并复核上述新特性、手机端固定图标直开与取消固定回归、机主使用长期 P-256 私钥正式签发 Windows 伴侣并验证 SmartScreen 首次启动、真实 115/阿里云盘账户与外部 WebDAV 服务端联调、硬盘休眠防唤醒验证以及整套新版包的端到端 OTA 升级验收。

详细阶段安排见 [`docs/ROADMAP.md`](docs/ROADMAP.md)，当前接手状态见 [`docs/HANDOFF.md`](docs/HANDOFF.md)。

## 包含的组件与第一方插件

### 核心底座
- **`hub-store`**（`adapters/hub-store/`）：社区插件市场界面与原生网关接入（Nginx/FCGI/Lua 与 systemd 服务）。
- **`hub-restore`**（`adapters/hub-restore/`）：NAS 重启及固件 OTA 后的开机自愈脚本、cron 任务与恢复服务。

### 第一方业务插件（共 8 款）
各插件在 UI、配置、数据与运行状态上彼此独立，后端默认通过独立 Unix Socket 接入网关：

| 插件目录 | 功能定位 |
| :--- | :--- |
| `adapters/devicemanager/` | 设备管家（系统遥测、硬盘 SMART 休眠保护、UPS 供电与关机策略、Windows 同窗监测） |
| `adapters/dockerctl/` | Docker 控制台（容器、镜像、Compose 编排、卷与网络管理及分级宿主授权） |
| `adapters/qbittorrent/` | qBittorrent 下载管理（内置受管容器管理与状态筛选） |
| `adapters/motrix/` | Motrix 下载管理与代理适配 |
| `adapters/115sync/` | 115 网盘同步 |
| `adapters/aliyundrivesync/` | 阿里云盘同步 |
| `adapters/webdav/` | WebDAV 远程文件传输与备份 |
| `adapters/pcbackup/` | PC 增量备份服务端及独立 Windows 便携伴侣适配 |

## 仓库结构与模块职责

```text
.
├── hub/                # Hub 核心底座：安装器、签名校验、部署维护、注册表、网关与服务后端
│   ├── services/       # 第一方业务插件后端核心实现
│   └── web/            # 插件市场前端构建产物与图标等静态资源
├── adapters/           # 核心适配（hub-store / hub-restore）及 8 款插件打包配置（spec/service/conf/ui）
├── assets/             # 原创矢量图标设计源（SVG）及导出输入
├── frontend/           # React + TypeScript + Vite 前端源码（市场与各插件独立工作台）
├── companion/          # 独立桌面客户端源码（companion/pcbackup/ Windows 增量备份伴侣，纯出站连接）
├── scripts/            # 目录打包（build_catalog.py）、伴侣打包验签、发布扫描（verify_release.py）与 UI 走查
├── tests/              # Python 单元/集成测试与前端构建一致性门禁
├── docs/               # 现行设计规范、平台约束、部署手册与交接快照
└── upstreams.lock.json # 第三方分发组件版本、校验和及历史参考仓库记录
```

## 文档导航

> **按需阅读**：首次接触仓库可从本节定位对应文档；日常处理具体任务时只需读取直接相关的部分，实际行为以当前代码为准。AI 协作开发以 [`AGENTS.md`](AGENTS.md) 为最高准则。

### 1. 总纲与规划
- [`AGENTS.md`](AGENTS.md)（入口：[`agent.md`](agent.md)）：Coding Agent 全局行为总纲、红线边界与协作纪律。
- [`docs/ROADMAP.md`](docs/ROADMAP.md)：P0–P3 阶段目标、进展对齐与暂不建设范围。
- [`docs/HANDOFF.md`](docs/HANDOFF.md)：当前最新开发状态快照与下一步待办。

### 2. 核心架构与通用规范
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)：模块职责、共存架构、生命周期交接与三类目录分离原则。
- [`docs/SECURITY_ARCHITECTURE.md`](docs/SECURITY_ARCHITECTURE.md)：全仓单机主安全模型、认证授权与高影响操作确认底线。
- [`docs/RUNTIME_CONSTRAINTS.md`](docs/RUNTIME_CONSTRAINTS.md)：RP05 硬件/固件实机边界、目录属主规律及客户端微前端坑点库。
- [`docs/NATIVE_ENTRY.md`](docs/NATIVE_ENTRY.md)：小米客户端原生入口读取层投影、`xmhub<id>` 键规与撤下方式。
- [`docs/FRONTEND_STACK.md`](docs/FRONTEND_STACK.md) / [`docs/UI_UX_DESIGN.md`](docs/UI_UX_DESIGN.md)：React/TS/Vite 前端工程结构、HyperGlass 视觉语言与全端交互规范。
- [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) / [`docs/UPSTREAMS.md`](docs/UPSTREAMS.md)：目录构建、一键部署/修复/卸载、及随包素材来源与许可。
- [`docs/VALIDATION.md`](docs/VALIDATION.md)：交付分级定义、测试维护纪律与 RP05 实机基线。

### 3. 插件专项文档
- [`adapters/devicemanager/DESIGN.md`](adapters/devicemanager/DESIGN.md)：设备管家采样策略、UPS 行为与 Windows 同窗监测契约。
- [`adapters/dockerctl/SECURITY.md`](adapters/dockerctl/SECURITY.md)：Docker 控制台双模式授权、`miot_central` 保护与 Compose 摘要信任。
- [`docs/PCBACKUP_COMPANION.md`](docs/PCBACKUP_COMPANION.md)：Windows 增量备份伴侣通信模型、便携包验签与使用排查。

### 4. 历史资料说明
早期阶段的原始验收报告与审计文档已从现行 `docs/` 清理，关键硬件结论已整合至 [`docs/RUNTIME_CONSTRAINTS.md`](docs/RUNTIME_CONSTRAINTS.md)（内附固定提交链接以备追溯）；历史归档不构成现行开发规范。

## 部署、开发与贡献

- **快速上手**：首次在 NAS 的 root SSH 终端执行 `install` 并设定局域网管理密码，之后通过同局域网浏览器访问 `https://<NAS-IP>:18443` 即可登录管理插件（登录后可从右上角菜单进入「重置密码」），具体命令与信任锚固定方式见 [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md#部署前检查)。
- **可控卸载**：默认卸载仅移除插件程序、服务与入口，保留插件配置及 `/nas/pool0` 用户数据；如需连带清理插件自身状态或受管组件，可通过 `hub.cli --clean-config` / `--clean-all` 或网页端卸载确认弹窗显式选择（详见 [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md)）。
- **开发与校验**：本地测试、发布校验与 PR 交付声明要求见 [`docs/VALIDATION.md`](docs/VALIDATION.md) 与 [`CONTRIBUTING.md`](CONTRIBUTING.md)；Windows 开发环境优先使用 PowerShell 7（`pwsh`）。

## 致谢

本项目在探索小米 NAS 插件体系的过程中，得益于社区先行者的开源实践，谨向以下项目与作者致谢：

- **[lvmaple/minas_plugin](https://github.com/lvmaple/minas_plugin)**（作者：[lvmaple](https://github.com/lvmaple)）：开源分享了 `sysmon`、`dockerctl`、`pcbackup`、`motrix` 等实用插件，为本项目在系统监控、容器管理、备份下载以及插件部署与持久化设计上提供了重要启发；同时也感谢作者在授权边界与致谢方式上的坦诚沟通。
- **[nijez/xiaomi-nas-plugin-market](https://github.com/nijez/xiaomi-nas-plugin-market)**（作者：[nijez](https://github.com/nijez)）：分享了小米 NAS 社区插件市场的先行探索，为本项目在插件目录结构、`bundle-v1` 清单格式及安装流程设计上提供了宝贵参考。

早期原型阶段曾通过适配器打包配置引用上述仓库的部分脚本与界面文件；随着架构演进，目前的插件市场与八款第一方插件前后端均已在本仓独立实现，当前源码树与发行包不再直接包含上述仓库的源码。随包分发的 `rclone` 程序以及 qBittorrent、Motrix 应用图标均取自各自官方项目，完整素材来源、历史参考记录与许可说明见 [`docs/UPSTREAMS.md`](docs/UPSTREAMS.md)。
