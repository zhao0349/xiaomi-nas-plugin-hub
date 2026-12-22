# HANDOFF.md — 当前开发交接快照

> **维护规则**：本文件仅记录当前有效状态与下一步可执行动作，禁止追加开发流水账、测试步骤或历史清单；按能力域划分的实机覆盖只维护在 [验收基线](VALIDATION.md#rp05-实机覆盖与边界)。任务完成后原地更新或删除旧条目，完整历史见 Git 提交与 PR。

## 当前状态

- **公开发布基线**：Hub `v1.6.0`（新增独立更新中心与一键批量更新/跨重启续跑/版本忽略、插件后台长任务后端直推通知通道、开发者模式 SSH 授权体验与 CLI 对齐、NVR 三视图统一播放器与全屏渐进模糊过渡、Docker 容器删除与局部刷新、全站轻量化轮询，以及小爱点歌台升级上游 `v2.13.16` 与 MIoT `v2026.12.21.0`，随版分发 SDK），全部十款第一方插件均已同步发布新版并列于[正式签名清单](https://github.com/zhao0349/xiaomi-nas-plugin-hub/blob/catalog/catalog.json)，[PC 备份 1.7.4](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/tag/plugin-pcbackup-v1.7.4) 随包提供正式 Windows 伴侣 `0.2.0` 的签名清单。[本版发行说明](releases/v1.6.0.md) · [维护者发布步骤](DEPLOYMENT.md#维护者发布-hub-或单个插件)
- **实机验证基线**：RP05（固件 `1.0.10.499`）已完成市场一键升级、原有九款第一方插件与两款外源样板的普通重启恢复、自定义安装与软件源管理、NVR 录制回放及蜂窝下载，以及正式 Windows 伴侣 `0.2.0` 的验签、SmartScreen、登录自启与 SMB 暂存目录隔离验证。逐项已测结论与已知边界见 [验收基线](VALIDATION.md#rp05-实机覆盖与边界)。

## 下一步行动

- 当前稳定版无阻断性待修复项；待有真实空白 RP05 设备或外部作者独立接入时，补验空白机首次公钥引导与公开附件端到端体验。[首次安装指南](INSTALL.md) · [插件开发指南](EXTENSION_DEVELOPMENT.md)

## 待补实测与暂缓项

- **出厂空白设备首装与外部作者首次使用**：待真实空白机与外部开发者独立验证。[首次安装指南](INSTALL.md) · [插件开发指南](EXTENSION_DEVELOPMENT.md)
- **PC 备份上传期间的手机文件列表表现**：Windows 端已验，手机端待补测。[Windows 伴侣指南](PCBACKUP_COMPANION.md)
- **115 与阿里云盘真实账号验收（暂缓）**：待取得对应开放平台 App ID 后补验扫码授权与断点传输。[云盘同步契约](CLOUDSYNC_API_CONTRACT.md)
- **WebDAV 公网访问与网盘兼容**：有可用域名、证书和外网客户端时，验证 DDNS 更新、公网入站和播放器拖动。个人 OneDrive 下载已在 RP05 验证，其他网盘按可用账号补验。[WebDAV 契约](WEBDAV_API_CONTRACT.md)
- **自定义非官方 Compose 引擎（暂缓）**：待有实际需求时补验授权安装、探测与撤权。[Compose 引擎信任规则](../adapters/dockerctl/SECURITY.md)
- **完整固件 OTA 自动恢复（长期暂缓）**：待 RP05 收到适用固件且机主决定升级时，升级前记录状态并在手动修复前复核自动恢复。[验收基线](VALIDATION.md#rp05-实机覆盖与边界)
