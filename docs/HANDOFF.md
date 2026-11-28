# HANDOFF.md — 当前开发交接快照

> **维护约定**：本文档仅描述当前有效状态，按下方 5 个固定章节原地更新。任务完成后须移除过时待办，状态变化后须替换旧结论，禁止在文末追加更新日志、历史阶段记录或重复维护全仓文档导航。完整历史请查阅 Git 提交、PR 与 Issue。

## 1. 当前基线与状态

- **当前工作**：阶段 3 前端闭环已完成并通过离线联调与无头浏览器走查——Docker 第四个标签页「存储卷与网络」已接入真实卷/网络列表、新建与带影响确认删除及系统/`miot_central` 保护禁用；WebDAV 已支持远程连接原位编辑（保留关联任务及同源同用户留空保密码，修改来源/账号提示重输并更正 `0600` 本地状态文件说明）；下载器已对齐 `status="error"` 异常展示与去重、「重试」动作、真实支持协议提示及页面可见性感知的轻量后台轮询。宿主管理边界见[插件安全规范](../adapters/dockerctl/SECURITY.md)。
- **PC 备份**：NAS 目标初始留空，机主从目录浏览器选择。Linux 发行验收从签名安装并修复后的 Hub 登录，创建两个独立目标，独立伴侣同步，核对文件内容和刷新后的状态，再默认卸载并核对用户文件。Windows 便携包以 CI 临时密钥验签并独立运行；正式分发与 Windows 桌面人工验收仍待完成。
- **下载与同步**：下载任务返回 `status="error"`、`category="stopped"`，由 `errorMessage` 和 `etaText` 给出失败原因并由前端去重渲染；重试和删除分别映射至 `resume` / `delete`。WebDAV 本地 5006 开关仅保存偏好。115 和阿里云盘的本地源目录错误提示已指向恢复原目录、恢复权限或重建任务。
- **实机证据**：PR #32 的局部结果及适用条件见[验证基线](VALIDATION.md)。当前阶段的发行验证使用本地 Linux、模拟数据池、4 环境无头 Chromium 走查及独立 Windows CI；RP05、官方小米客户端和外部账号仍待对应环境验收。

## 2. 正在推进的任务

- [ ] 在获得机主明确授权后，于 RP05 真机部署新版本并执行 L6 联合验收（含小米桌面/手机端、Docker 卷与网络、下载后台进度与异常重试、WebDAV 编辑连接、PC 备份真机配对与 Windows 10/11 桌面托盘/SmartScreen 实测），同时采集数据池权限/SMB 兼容性实测证据以评估 P1-C。
- [ ] **伴侣端正式签名发布通道**：由机主离线持有长期 ECDSA P-256 发行私钥（不使用 CI 临时测试密钥），通过正式 GitHub Release 发布签名便携包，将长期公钥 SHA-256 指纹固化至发行说明及 `verify_pcbackup_companion.py --public-key-sha256` 检查，并向 NAS `<plugin data>/companion/companion-release.json`（可通过 `--companion-release-manifest` / `COMPANION_RELEASE_MANIFEST` 指定）投递已签名发行清单。

## 3. 下一步行动

1. 在机主授权后按 [`docs/DEPLOYMENT.md`](DEPLOYMENT.md) 部署至 RP05 实机，逐项验收：信任锚与 `repair`、原生入口投影、诊断导出、桌面/手机客户端交互、`FolderBrowserModal`、`dockerctl` 宿主模式与卷/网络管理、下载异常重试与自动轮询、WebDAV 连接编辑及 `pcbackup` 真机 TLS `:18443` 配对与大文件断点恢复。
2. 补齐伴侣端正式签名发布通道（托管机主长期 P-256 私钥、正式 GitHub Release 分发、固化长期公钥指纹并接入 NAS `<plugin data>/companion/companion-release.json`）。
3. 依据 RP05 实机数据池属主与 SMB 兼容证据评估 P1-C，后续按 [`docs/ROADMAP.md`](ROADMAP.md) 推进 P3 正式发行与文档/合规收尾。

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
