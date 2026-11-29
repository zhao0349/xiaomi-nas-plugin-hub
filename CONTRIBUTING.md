# 贡献指南

## 开发前确认

1. 请先阅读 [`AGENTS.md`](AGENTS.md)、[`docs/VALIDATION.md`](docs/VALIDATION.md) 与 [`docs/HANDOFF.md`](docs/HANDOFF.md)。
2. 每次提交与 PR 聚焦单一阶段目标或单一插件改动，避免夹带无关重构或目录搬迁。
3. **严禁**将真实设备信息（IP、SN、账号 ID、私钥、令牌、备份归档或本地私密路径）写入代码、文档、测试或提交记录。
4. 复制、打包或引入上游第三方组件前，须先核实许可证与再分发条件，并保留原始版权及声明（见 [`docs/UPSTREAMS.md`](docs/UPSTREAMS.md)）。

## 提交与 PR 要求

- 提交前至少运行与改动相关的检查：`git diff --check`、受影响文档的相对链接检查，以及对应的单元测试/前端构建门禁。
- 功能类与缺陷修复类 PR 须使用 [`.github/pull_request_template.md`](.github/pull_request_template.md)，在文末如实填写 `docs/VALIDATION.md` 规定的四项交付声明；不得将单测、Mock 或离线模拟结果写成“已完成”或“真机可用”。
- 涉及 UI 改动时写明已测客户端（局域网浏览器 / Windows 桌面壳 / 手机 WebView）；涉及配置或状态迁移时写明升级与回退影响。
- 本项目当前仍为私有开发仓库，尚未确立对外的项目开源许可证。
