# HANDOFF.md — 当前开发交接快照

> **维护规则**：本文件只记录当前有效状态与下一步可执行动作，禁止追加开发流水账或历史清单。任务完成后直接原地更新或删除旧条目；完整历史请查阅 Git 提交与 PR。

## 1. 当前基线与状态

- **主干代码基线**（PR #62，`e1a4b28`）：
  - 核心能力：已实现 Hub 底座、原生入口按需投影（`pluginhub` + `xmhub<id>`）、8 款第一方插件、`dockerctl` 宿主级权限模式（`DISABLED → PENDING → ENABLED`）、`devicemanager` UPS 断电监控与 Windows 同窗只读连接、`pcbackup` 独立纯出站 Windows 便携伴侣、`scripts/deploy.sh` 一键部署/修复/两档受控清理与白名单诊断导出。
  - RP05 `1.0.10.499` 已部署此版本的 Hub 和全部 8 款插件。普通整机重启后，9 项服务均自动恢复，原信任锚可继续验证签名目录，原管理密码可在局域网面板重新登录。5 项原厂应用的注册状态保留。Windows 小米智能存储客户端可打开原厂应用市场、迅雷、百度网盘和影视，也可从社区插件市场进入 Docker 控制台和设备管家并返回市场。重启、文件、下载及原厂共存结果见 [`VALIDATION.md`](VALIDATION.md)。
- **实机验证基线**：
  - **RP05 `1.0.9.464`（2026-11-28 已验，详情见 [`VALIDATION.md`](VALIDATION.md)）**：旧版签名包部署与重启自动恢复、官方应用状态观测、Windows 市场打开与桌面新固定图标首击、设备管家 SMART / 24h / 短时断电（~23s 进原厂 `sleep`）与 Windows 同窗倒计时、qBittorrent / Motrix 实际下载、WebDAV 上传下载与 SMB 读回、`pcbackup` + CI 测试密钥便携包实机增量同步/断点续传/托盘恢复。
  - **RP05 `1.0.10.499`（2026-11-29 已确认的平台事实）**：数据池普通目录归机主 UID/GID（实测 `0774`/`0775`）；OTA 首次开机 `/etc/syshotplug/ota/01.sysclean` 会删除 `/home/rootx`，Cronie 1.7.2 未设 `HOME=/` 会因 `chdir(/home/rootx)` 失败跳过 `@reboot`，实机探针及重启确认显式 `HOME=/` 可正常执行 `boot-restore.sh`。

## 2. 正在推进的任务

- [ ] **摄像头录像增量验收**：纯索引历史查询、友好原片归档补丁、有限范围连续回放与准备/导出任务已接入。沿用2026-11-30 Phase 0的ARM64录制、官方蜂窝媒体和宿主下载证据，不重做通用探针。本地 Linux Chrome 158 已补通 UI 巡检及合成 H.264+PCMA→AAC 多原片 fMP4 MSE 连续声画与交互验证（不含 HEVC MSE）；CI 补丁空白检查兼容已修复。待获准候选环境验证新档案、真实 HEVC+PCMA 连续声画、正式目录蜂窝保存、续签/网络恢复；默认仍为30秒。具体接续见 [NVR_LOCAL_ACCEPTANCE.md](NVR_LOCAL_ACCEPTANCE.md)，接口见 [NVR_API_CONTRACT.md](NVR_API_CONTRACT.md)。
- [ ] **Windows 伴侣正式发行（机主操作）**：使用机主离线持有的长期 ECDSA P-256 发行私钥对便携包签名，发布 GitHub Release 并固定公钥指纹，向 NAS 提供正式签名的 `companion-release.json`（此前实测便携包使用的是 CI 临时密钥）。

## 3. 下一步行动

> **前置门禁**：以下真实 NAS 操作必须事先获得机主明确授权，未经授权严禁连接或变更设备。

1. 在局域网面板右上角「重置密码」后复核重新登录及旧会话失效。
2. 在手机小米智能存储 App 检查新版市场和插件图标，复核固定、直开与取消固定。
3. 新建独立下载样本，在 SMB 与小米 App 中用机主账号验证打开、删除文件。

## 4. 阻塞及未验证事项

- **桌面端升级缓存边界**：升级 Hub 前已处于打开状态的 Windows 客户端仍持有旧启动清单，需重启客户端或在当前会话打开一次官方市场内插件后，新固定入口才会命中首击直开。
- **尚未在实机验证的能力/场景**：
  - 手机端独立原生入口与固定图标直开/取消固定回归；
  - 使用当前安装验证完整固件 OTA 升级后的自动恢复；
  - 涉及数据池读写的服务整服务非 root 降权实机测试；
  - 真实 115 / 阿里云盘开放平台账号同步、外部 WebDAV 服务端、机械硬盘休眠防唤醒；
  - Windows 带 Internet 来源标记（Mark of the Web）的 SmartScreen 首次双击启动、HKCU 开机自启重启恢复、SMB 对 `.tmp`/隐藏暂存目录的可见性。

## 5. 关键检查入口

- [`VALIDATION.md`](VALIDATION.md)：RP05 实机基线记录、未验证项与 PR 交付门槛
- [`DEPLOYMENT.md`](DEPLOYMENT.md)：目录打包、`scripts/deploy.sh` 部署/升级/修复/卸载与排障步骤
- [`NATIVE_ENTRY.md`](NATIVE_ENTRY.md)：原生投影键名（`xmhub<id>`）、Windows 客户端启动清单与撤下边界
- [`PCBACKUP_COMPANION.md`](PCBACKUP_COMPANION.md)：Windows 伴侣打包签名与正式发行前未闭环项
- [`RUNTIME_CONSTRAINTS.md`](RUNTIME_CONSTRAINTS.md)：RP05 固件、目录权限、Cronie/OTA 与客户端壳限制
