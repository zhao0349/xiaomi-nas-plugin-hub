# 贡献指南

欢迎提 Issue 反馈兼容问题或使用故障，也欢迎直接提 PR 修 Bug、完善文档或改进已有插件。本项目以 GNU General Public License 第 3 版（`GPL-3.0-only`）公开发布，维护范围为仓内的第一方插件和底座；第三方组件与素材许可见 [`COPYING.md`](COPYING.md) 与 [`docs/UPSTREAMS.md`](docs/UPSTREAMS.md)。

## 本地开发环境

- **后端与构建脚本**：准备 Python 3.12+、Git 与 OpenSSL。完整测试、目录打包和图标校验还需要 Pillow，可在虚拟环境中运行 `python -m pip install Pillow` 安装。
- **前端开发与完整测试**：使用 Node.js 22（与根目录 `.nvmrc` 一致）和 npm。首次运行前在仓库根目录执行 `npm ci --no-audit --no-fund` 安装锁定的依赖。
- **Windows 伴侣端（仅修改 `companion/pcbackup/` 时需要）**：安装 `companion/pcbackup/requirements-build.txt` 中的打包依赖。
- **Shell 建议**：在 Windows 开发机上优先使用 PowerShell 7（`pwsh`）。

## 常用开发与检查命令

提交前请按改动范围跑通对应的本地检查：

```bash
# Python 静态检查（与 CI 门禁保持一致，规则见根目录 ruff.toml）
python -m pip install ruff==0.17.6
ruff check hub scripts companion plugin_sdk adapters tests

# 完整测试，包含前端单测、类型检查、构建及产物比对
python -X utf8 -m unittest discover -s tests -v

# 单独验证前端时，在仓库根目录运行
python -X utf8 -m unittest discover -s tests -p test_frontend_build_gate.py -v

# 涉及前端或演示站改动时，同步校验在线/离线演示站
npm run typecheck:demo && npm run build:demo && npm run test:demo
```

仓库根目录提供了可选的 [`.pre-commit-config.yaml`](.pre-commit-config.yaml)，可在本地提交前检查冲突标记、工作流配置（`actionlint`）、Shell 脚本（`shellcheck`）、YAML 语法、文件末尾换行与 Ruff 规则；CI 会对工作流、Shell 脚本、YAML 语法、文件末尾换行与 Ruff 规则执行同等强制门禁：

```bash
# 安装并启用本地 Git 钩子（可选）
python -m pip install pre-commit
pre-commit install

# 手动对全仓运行所有钩子
pre-commit run --all-files
```

需要验证目录打包和签名链路时，可按 CI 的离线方式生成测试目录。以下命令跳过 WebDAV 外部程序、NVR 引擎及小爱点歌台的 Songloft 引擎与 MIoT 包，无需下载这些组件或安装 Go。产物仅供测试，正式打包请按[部署手册](docs/DEPLOYMENT.md#打包与离线构建目录)准备完整依赖。

```bash
python -X utf8 scripts/build_catalog.py --allow-missing-rclone --allow-missing-mibee-nvr --allow-missing-songloft --output artifacts/dev-catalog
python -X utf8 scripts/verify_release.py --allow-missing-rclone --allow-missing-mibee-nvr --allow-missing-songloft --catalog-dir artifacts/dev-catalog
```

省略 `--signing-key` 且未设置 `XMHUB_SIGNING_KEY` 时，首次构建自动创建本机开发私钥，后续复用。隔离测试或 CI 可用 `--signing-key <临时私钥路径> --create-key` 在仓库与输出目录之外创建独立密钥。

如果本次只改动文档或纯文案，运行 `git diff --check` 并确认修改到的相对链接与锚点有效即可，无需补充无意义的程序测试。

## 开发边界与代码规范

- **改动尽量聚焦**：单个 PR 聚焦一个明确的问题或单一插件，不要顺手夹带无关重构或大面积目录搬迁。
- **不碰原厂组件与用户数据**：不要修改、接管或替换小米官方应用市场与原厂应用，也不要触碰 `/nas/pool0/*/bak`；插件程序文件、配置状态与用户数据目录严格分离。
- **严守隐私与凭据边界**：绝对不要把真实 NAS 的 IP、SN、机主账号 ID、私钥、密码、Token、原始日志或本地备份写进代码、测试、文档、提交记录或截图里。
- **第三方依赖与素材合规**：复用或打包任何上游程序、脚本、图标或静态资源前，务必核清许可证与再分发条件，保留原始版权声明，并同步更新 [`docs/UPSTREAMS.md`](docs/UPSTREAMS.md) 与 `upstreams.lock.json`。
- **按需查阅专项文档**：修改核心生命周期、固件兼容逻辑或涉及验收口径时，可以按需查阅 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)、[`docs/RUNTIME_CONSTRAINTS.md`](docs/RUNTIME_CONSTRAINTS.md) 与 [`docs/VALIDATION.md`](docs/VALIDATION.md)。

## 提交 Pull Request

- 请按 [`.github/pull_request_template.md`](.github/pull_request_template.md) 写清楚本次改了什么、解决了什么问题，以及实际运行过的命令与输出结论。
- 功能类或缺陷修复类 PR 需在文末按 [`docs/VALIDATION.md`](docs/VALIDATION.md) 如实填写四项交付声明（纯文档或文案修改仅填适用项）；请严格区分离线单测/Mock 结果与真机实测结果，不要把离线通过写成“真机已验”。
- 改动前端或交互逻辑时，注明实际测试过的客户端环境（局域网浏览器 / Windows 小米桌面端 / 手机端 WebView），并在合并前同步复查 `demo/` 的兼容性（样式导入、Mock 接口契约与新增外链/跳转的可达性或拦截处理，见 [`docs/FRONTEND_STACK.md`](docs/FRONTEND_STACK.md#演示站同步与复查清单)），尽量在同一次 PR 内保持演示站与实际改动同步；涉及配置格式、状态文件或目录布局变化时，说明升级迁移与回退影响。

## 使用 AI 辅助开发

如果你使用 Coding Agent 协助改代码，请让智能体直接遵循仓库根目录的 [`AGENTS.md`](AGENTS.md)（当前有效状态快照见 [`docs/HANDOFF.md`](docs/HANDOFF.md)）；人类开发者按本页说明参与即可，无需专门阅读智能体规范。

### 更新构建依赖

Windows 伴侣使用 CPython 3.12 x64 的 wheel。更新 `companion/pcbackup/requirements-build.txt` 时，从对应 PyPI 正式版本取得 Windows wheel（或通用 wheel）的 SHA-256；Pillow 还需 Linux x86-64 CPython 3.12 wheel，供 CI 和发行校验复用。保持 `--require-hashes`，不要为修复安装错误而去掉摘要。更新工作流 Action 时使用官方版本对应的完整提交 SHA；更新 CNB 基础镜像时使用官方 Python 多架构镜像索引的摘要。
