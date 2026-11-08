# Xiaomi NAS Plugin Hub

整合小米智能存储第三方插件的管理入口，让社区插件市场与小米官方应用市场共存。

本项目计划基于 [nijez/xiaomi-nas-plugin-market](https://github.com/nijez/xiaomi-nas-plugin-market) 的市场机制，逐步适配 [lvmaple/minas_plugin](https://github.com/lvmaple/minas_plugin) 的插件。非小米官方项目，不代表上游作者背书。

**当前状态：已完成 M0 基线核实、M1、M2（`dockerctl` `1.0.0-hub.1` + `pcbackup` `1.6.4-hub.1`）、M3（M3a `motrix` `0.3.30-hub.1` + M3b `webdav`、`qbittorrent`、`115sync`、`aliyundrivesync`）、M4（统一分类/导航/版本状态、响应式插件中心服务 `hub/server.py` 与固定版本发布校验 `scripts/verify_release.py`）以及 Issue #7（合并 `sysmon` 与 `devicemanager` 为单一自研监控插件“设备管家” `devicemanager` `1.0.0-hub.1`，标准目录共 8 款插件），并启用 GitHub Actions CI 全链路自动验证；RP05 的 `pluginhub` 单入口已完成授权部署、官方目录刷新及所有者手机移动网络验收；设备管家 `1.0.0-hub.4` 已部署，Windows 与手机端主要流程验收通过，旧前端修复已停止；后续重写采用局域网直连完整体验与 App 内按能力降级，直连面板尚未实现，云盘账号与本项目重启/OTA 验收仍待完成。** 本仓库未复制上游源码。实机结果见 [单入口实现与验收](docs/NATIVE_ENTRY.md) 与 [旧前端客户端验收](docs/LEGACY_CLIENT_ACCEPTANCE.md)。

## 目标

- 保留官方市场及迅雷、百度网盘等官方应用的安装、更新路径。
- 社区市场作为独立应用入口，统一第三方插件的安装、更新、卸载和版本状态。
- 保留插件独立后端，逐个适配；管理流程稳定后，再统一常用界面。
- 保留用户数据、任务和凭据，明确升级、卸载及重启恢复的归属。

## 范围

整合系统监控能力为单一插件“设备管家”（`devicemanager`，合并原 `sysmon` 的多传感器/风扇/UPS 断电保护与设备管家的 24h 历史趋势、SMART 休眠保护及 Docker 只读统计），并接入 `dockerctl`、`pcbackup`、`motrix`、`webdav`、`qbittorrent`、`115sync`、`aliyundrivesync` 共 8 款插件。ERP 示例和未实现的夸克插件不属于首轮范围。

不开发 root 获取工具，不替换官方市场，不绕过官方包验签，不承诺所有机型或 OTA 兼容，不在首轮构建统一下载/备份引擎。

## 开发入口

1. 阅读 [AGENTS.md](AGENTS.md) 与 [开发交接](docs/HANDOFF.md)。
2. 按 [路线图](docs/ROADMAP.md) 执行首个未完成阶段。
3. 先读 [开发与运行环境限制](docs/RUNTIME_CONSTRAINTS.md)，再依据 [架构设计](docs/ARCHITECTURE.md)、[安全架构规范](docs/SECURITY_ARCHITECTURE.md)、[监控合并设计](docs/MONITORING_MERGE.md)、[UI/UX 设计规范](docs/UI_UX_DESIGN.md)、[前端技术栈约定](docs/FRONTEND_STACK.md)、[上游记录](docs/UPSTREAMS.md) 和 [验证计划](docs/VALIDATION.md) 做小批次提交。
4. 真机阶段遵循 [部署与回退计划](docs/DEPLOYMENT.md)。

项目文档描述的是目标设计；只有带证据的完成记录才代表实现。

## 本地构建与测试

```powershell
# 运行离线单元测试（签名校验、注册表锁与冲突检查、8 款插件生命周期与重启恢复、统一设备管家采样与 UPS 策略、插件中心 Web 服务与发布校验）
python -X utf8 -m unittest discover -s tests -v

# 基于已检出的锁定提交 minas_plugin 与 xiaomi-nas-plugin-market 本地构建 8 插件签名目录并执行发布校验
python -X utf8 scripts/build_catalog.py --minas-dir <path-to-minas_plugin> --market-dir <path-to-market> --signing-key <path-to-key.pem> --output artifacts/catalog
python -X utf8 scripts/verify_release.py --catalog-dir artifacts/catalog
```
