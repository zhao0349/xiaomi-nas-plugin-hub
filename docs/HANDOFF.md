# HANDOFF.md — 当前开发交接快照

> **维护规则**：本文件只记录当前有效状态与下一步可执行动作，禁止追加开发流水账或历史清单。任务完成后直接原地更新或删除旧条目；完整历史请查阅 Git 提交与 PR。

## 当前状态

- 仓库提供 Hub、九款独立插件和 Windows 备份伴侣。RP05 上已验证签名目录更新、局域网密码登录，以及固件 `1.0.10.499` 普通重启后的恢复。按版本和入口划分的已测范围见 [验收基线](VALIDATION.md)。
- 九款第一方插件均已列入[正式签名清单](https://github.com/zhao0349/xiaomi-nas-plugin-hub/blob/catalog/catalog.json)，每款都有可匿名下载的独立 `.mihub` 发行附件。默认分支的 Actions 已完成插件签名和发布，GitHub Latest 仍指向 Hub v1.1.0。[维护者发布步骤](DEPLOYMENT.md#维护者发布-hub-或单个插件)
- NVR 已部署到 RP05，可按摄像机时段持续录制或监听画面变动，支持按时间轴回看及录像管理中的原片播放、导出和索引清理。各入口和移动网络的覆盖范围见 [NVR 契约](NVR_API_CONTRACT.md)。
- RP05 上的候选 Hub 1.2.0 已通过浏览器实测：115 云备份 0.1.8 可从正式签名清单和公开 Release 下载安装，也可上传同一发行方的插件包安装。卸载移除了程序、服务、入口和旧包并保留配置，篡改签名的上传在预览阶段被拒绝。实测使用设备回环上的候选实例、真实插件目录和系统服务；下载取消已通过本地流式测试，尚未在 RP05 上单独验收。[115 云备份发行页](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/tag/plugin-115sync-v0.1.8)
- RP05 固件 `1.0.10.499` 已部署 Hub 1.3.1。机主已在小米智能存储 Android 客户端验证手动安装可以打开系统文件选择器并选择 `.mihub` 包。局域网市场已验证开发者模式的 root SSH 授权和已装一方插件的验签盾牌。设备上的安装器已验证同签升级、跨签拒绝、卸载后换签和未签名覆盖确认。[手动安装第三方插件](DEPLOYMENT.md#手动安装第三方插件)

## 下一步行动

[v1.1.0](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/tag/v1.1.0) 为首个公开稳定版。Hub、九插件目录和 Windows 伴侣均已正式签名，11 个发行附件已验证可匿名下载。当前可使用正式 Windows 包补测 SmartScreen、登录自启和 SMB 暂存目录可见性。[首次安装指南](INSTALL.md) · [发行步骤](DEPLOYMENT.md#正式安装包的分发与核对)

## 待补实测与发行条件

- 115 和阿里云盘的真实账号验收暂缓。取得某个平台的开放平台 App ID 后，即可在对应插件扫码授权，以独立样本验证上传、下载和断点恢复，核对 NAS 与云端的文件内容。[云盘同步契约](CLOUDSYNC_API_CONTRACT.md)
- 外部 WebDAV 验收暂缓。待有可用服务器后，通过插件上传并下载测试文件，核对下载内容与原文件一致。[WebDAV 契约](WEBDAV_API_CONTRACT.md)
- 自定义 Compose 引擎的实机验收暂缓。待有使用非官方构建的实际需求时，再验证授权后的安装、版本探测及撤权后的停用行为。[Compose 引擎信任规则](../adapters/dockerctl/SECURITY.md)
- 完整固件 OTA 后的自动恢复验收长期暂缓。待小米向这台 RP05 推送适用固件且机主决定升级时，记录升级前的插件安装与固定状态，升级后在手动修复前核对 Hub、原生入口和已安装插件能否自动恢复并正常使用。[验收基线](VALIDATION.md)
- RP05 已实测「关于」中的版本、检查更新和无新版提示。下一次发布高于 `1.1.0` 的稳定版时，再实测从公开 Release 下载、安装、重连以及新版生效。[发行和核对步骤](DEPLOYMENT.md#正式安装包的分发与核对)
- Windows 伴侣 `0.2.0` 便携包和 `companion-release.json` 已随正式 Release 提供。RP05 的 PC 备份 `1.7.0-hub.9` 已通过 Edge 网页冷启动伴侣实测。在 NAS 网页提供正式伴侣下载时，还需按指南配置已签名清单及公钥指纹。[Windows 伴侣指南](PCBACKUP_COMPANION.md)
