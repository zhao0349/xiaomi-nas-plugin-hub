# Xiaomi NAS Plugin Hub

整合小米智能存储第三方插件的管理入口，让社区插件市场与小米官方应用市场共存。

本项目计划基于 [nijez/xiaomi-nas-plugin-market](https://github.com/nijez/xiaomi-nas-plugin-market) 的市场机制，逐步适配 [lvmaple/minas_plugin](https://github.com/lvmaple/minas_plugin) 的插件。非小米官方项目，不代表上游作者背书。

**当前状态：已完成 M0 基线核实、M1（`sysmon` `1.0.1-hub.1`）、M2（`dockerctl` `1.0.0-hub.1` + `pcbackup` `1.6.4-hub.1`）、M3（M3a `motrix` `0.3.30-hub.1` + M3b 市场内 `devicemanager`、`webdav`、`qbittorrent`、`115sync`、`aliyundrivesync`）及 M4（统一分类/导航/版本状态、响应式插件中心服务 `hub/server.py` 与固定版本发布校验 `scripts/verify_release.py`），并启用 GitHub Actions CI 全链路自动验证；等待真机与云盘账号授权验证。** 本仓库未复制上游源码，也未操作 NAS。

## 目标

- 保留官方市场及迅雷、百度网盘等官方应用的安装、更新路径。
- 社区市场作为独立应用入口，统一第三方插件的安装、更新、卸载和版本状态。
- 保留插件独立后端，逐个适配；管理流程稳定后，再统一常用界面。
- 保留用户数据、任务和凭据，明确升级、卸载及重启恢复的归属。

## 范围

优先完成 `sysmon` 的市场化试点，再接入 `dockerctl`、`pcbackup`、`motrix`。现有市场的设备管家、WebDAV、115、阿里云盘及 qB 插件按需验证。ERP 示例和未实现的夸克插件不属于首轮范围。

不开发 root 获取工具，不替换官方市场，不绕过官方包验签，不承诺所有机型或 OTA 兼容，不在首轮构建统一下载/备份引擎。

## 开发入口

1. 阅读 [AGENTS.md](AGENTS.md) 与 [开发交接](docs/HANDOFF.md)。
2. 按 [路线图](docs/ROADMAP.md) 执行首个未完成阶段。
3. 依据 [架构设计](docs/ARCHITECTURE.md)、[上游记录](docs/UPSTREAMS.md) 和 [验证计划](docs/VALIDATION.md) 做小批次提交。
4. 真机阶段遵循 [部署与回退计划](docs/DEPLOYMENT.md)。

项目文档描述的是目标设计；只有带证据的完成记录才代表实现。

## 本地构建与测试

```powershell
# 运行离线单元测试（签名校验、注册表锁与冲突检查、9 款插件生命周期与重启恢复、插件中心 Web 服务与发布校验）
python -X utf8 -m unittest discover -s tests -v

# 基于已检出的锁定提交 minas_plugin 与 xiaomi-nas-plugin-market 本地构建 9 插件签名目录并执行发布校验
python -X utf8 scripts/build_catalog.py --minas-dir <path-to-minas_plugin> --market-dir <path-to-market> --signing-key <path-to-key.pem> --output artifacts/catalog
python -X utf8 scripts/verify_release.py --catalog-dir artifacts/catalog
```
