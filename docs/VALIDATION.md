# 验证基线与测试规范

本文件汇总当前全仓的验证基线、RP05 真机能力覆盖与未测边界、测试维护纪律，以及功能类 PR 必须遵守的四项交付声明规范。若与 [`AGENTS.md`](../AGENTS.md) 冲突，以 `AGENTS.md` 为准。

## 1. 当前验证基线

### 自动化离线与 CI 门禁

`CI` 在创建/更新 PR、向 `main` 合入新提交以及手动触发 `workflow_dispatch` 时运行。PR 接收任意目标分支以支持叠加 PR，而功能分支的普通 `push` 不再重复触发整套检查；PR 会检查相对目标分支 `merge-base` 的完整差异（并检出 GitHub 默认的 PR 合并结果），`main` 则只检查当次推送差异。手动完整检查适合主动预检与发行前复核，但不能替代 PR 的必需门禁检查。

在普通 PR 或 `main` 推送中，若改动仅涉及文档、`demo/**` 或独立部署工作流 `.github/workflows/deploy-demo-pages.yml`（具体范围由 [CI 工作流](../.github/workflows/ci.yml) 的路径分类规则判定），仅运行差异空白检查、Markdown 相对链接检查、文档反流水检查（`python scripts/check_docs_hygiene.py`）和源码隐私扫描（`python scripts/verify_release.py --scan-source-only`）；其余变更及手动触发的验证范围如下。同时，改动命中 `frontend/**`、`demo/**` 或演示站图标资源时，会一并触发 [Demo Pages 工作流](../.github/workflows/deploy-demo-pages.yml) 在 PR 阶段执行 `npm run typecheck:demo`、`npm run build:demo` 与 `npm run test:demo`，并在合入 `main` 后自动构建发布在线演示站与离线体验包：

| 触发与变更范围 | Linux Python 单测与离线目录 E2E | Linux 前端构建门禁（Node / npm） | Linux 四环境浏览器走查 | Windows 伴侣构建与 `.exe` E2E |
| --- | --- | --- | --- | --- |
| PR 或 `main` 推送，仅涉及文档、`demo/**` 或 `.github/workflows/deploy-demo-pages.yml` | 跳过 | 跳过 | 跳过 | 跳过 |
| PR，改动仅涉及非 UI 路径（如 `hub/cli.py`、`hub/services/xiaomi_*.py`、`adapters/songloft/`、`adapters/micloudbackup/`（不含 `styles.css`）、`adapters/*/spec.json`、`adapters/hub-restore/`、`companion/`、`plugin_sdk/`、非走查脚本或纯 Python 单测） | 完整运行（含分片 1 纯 Python 前端静态检查） | 跳过 | 跳过 | 按 Windows 路径规则判定 |
| PR，改动涉及离线走查依赖的业务后端、未来共享源码根或适配器资产（`hub/` 除 `cli.py` / `xiaomi_*.py` 外、`shared/plugin_runtime/`、已登记的 `shared/plugin_families/`、`adapters/devicemanager/runtime/server.py`、`adapters/*/assets/`、走查脚本等） | 完整运行（含分片 1 纯 Python 前端静态检查） | 跳过 | 完整运行 | 按 Windows 路径规则判定 |
| PR，改动涉及前端源码/构建产物/配置或 Vite 图标源（`frontend/`、`hub/web/`、`adapters/*/ui/`、`assets/icons/`、`adapters/motrix/assets/motrix.png`、`adapters/qbittorrent/licenses/qbittorrent-tray.svg`、`tests/test_frontend_build_gate.py`、`package.json`、`eslint.config.*` 等） | 完整运行 | 完整运行（全部 7 项） | 命中 UI 表面时运行 | 按 Windows 路径规则判定 |
| 非纯文档的 `main` 推送 | 完整运行 | 完整运行 | 完整运行 | 按 Windows 路径规则判定 |
| 手动 `workflow_dispatch`、`merge_group`、`refs/tags/*` 或无法可靠确定变更范围 | 完整运行 | 完整运行 | 完整运行 | 完整运行 |

[CI 工作流](../.github/workflows/ci.yml) 通过 `scripts/ci_classify_scope.py` 的正向路径白名单分别判定是否需要执行 Windows 伴侣验证、前端构建门禁与四环境浏览器走查（跨范围重命名按新旧两个路径联合判定）：仅当变更命中 Windows 伴侣源码、PC 备份适配器（不含 `adapters/pcbackup/ui/`）、共享 Hub 核心与 `shared/plugin_runtime/`、相关构建/测试夹具或基础发布元数据/工作流时才触发 Windows 验证；仅当变更命中前端源码、构建产物、Vite 图标源（含 `assets/icons/`、`adapters/motrix/assets/motrix.png` 与 `adapters/qbittorrent/licenses/qbittorrent-tray.svg`）、构建/Lint 配置或前端门禁测试时才触发 `verify-frontend` 的 Node/npm 前端构建门禁；仅当变更命中 UI 渲染与离线走查真实依赖的业务后端与共享源码根（`hub/` 除未接入走查的 `hub/cli.py` 与 `hub/services/xiaomi_*.py` 外、`shared/plugin_runtime/`、已登记的 `shared/plugin_families/`（`cloudsync`、`downloader`、`xiaomi_account`）、`adapters/devicemanager/runtime/server.py`、已接入走查的 `adapters/*/ui/` 与 `adapters/*/assets/`、`adapters/micloudbackup/ui/styles.css`、`adapters/qbittorrent/licenses/qbittorrent-tray.svg`）或走查脚本时才触发四环境浏览器走查；非纯文档的 `main` 推送始终执行完整前端构建门禁与浏览器走查。Dependabot 提交的 `companion/pcbackup/requirements-build.txt` 更新也会命中伴侣目录从而触发完整 Windows 验证。

Linux 端在 `changes` 路径分类与文档检查通过后，并行启动四类验证作业并汇总到轻量门禁作业 `verify`：

- `verify-python`：保留 `unittest.TestLoader().discover("tests")` 发现语义（不含独立运行的前端构建门禁）并按耗时权重均衡拆分为 4 个并行分片执行，同时在首个分片执行 Ruff 静态检查，提供 `.nvmrc` 对应 Node 运行时但不安装 `node_modules`；当 `frontend_needed=false` 且非强制全量导致 `verify-frontend` 跳过时，分片 1 会以 `SKIP_FRONTEND_BUILD_GATE=1` 单独运行 `tests.test_frontend_build_gate`，确保 5 项纯 Python 静态闭包、CSP、样式与走查断言检查常驻执行而不重复运行。
- `verify-frontend`：仅在变更命中前端构建门禁范围（或非纯文档的 `main` 推送、强制全量运行）时触发，独立安装前端依赖并运行 `tests/test_frontend_build_gate.py` 全部 7 项用例，覆盖前端单测、`npm run build`（含 TypeScript 类型检查）与构建产物一致性校验。
- `verify-ui-smoke`：仅在变更命中 UI 巡检范围（或非纯文档的 `main` 推送、强制全量运行）时触发，安装前端依赖与中文字体后执行四环境浏览器走查与基础无障碍门禁，并在非取消运行时上传巡检证据 `ui-smoke-walkthrough-evidence-<run_attempt>`。
- `verify-e2e`：以 `root` 切换用户验证 Unix Socket 代理组隔离权限、使用临时密钥构建并验签 Plugin SDK，随后完成签名目录校验、隐私规则扫描，并在隔离的 Linux 根目录安装与修复后使用安装产物跑通 PC 备份端到端测试（以测试进程替代 `systemd`）。

Windows 端则在需要验证时并行构建独立伴侣，并由 `.exe` 端到端脚本先对同一份便携 ZIP 验签后再解压实跑。

如果本地容器禁止创建 Unix Socket，代理、安装后的跨进程通信以及部分测试启动器将无法运行。应在支持套接字的 Linux CI 中补验，不必因此占用 NAS；反过来，Linux 用例和 Windows 测试替身也不能代替 Windows 原生伴侣验证。

并发控制上，同一 PR 的新提交会取消尚未跑完的旧运行，而 `main` 推送与手动检查使用独立并发组，互不取消。两个必需检查固定保留 `Unit Tests, Link Check & Offline Catalog E2E`（由轻量汇总门禁作业 `verify` 承担）与 `Windows Companion PyInstaller Build & .exe E2E` 原名；`verify` 以 `always()` 监听 `changes` 与四个并行 Linux 子作业结果，在路径分类失败、任一必跑子作业未成功或运行被取消时都会失败阻断（仅在文档类变更被范围判断明确许可时才跳过整组验证；非前端或非 UI 变更按路径规则跳过 `verify-frontend` / `verify-ui-smoke` 时，其余必跑子作业全部成功即通过）。日后若启用 GitHub merge queue，须同步补充 `merge_group` 触发器并保持全量验证。

缓存方面，`verify-frontend` 与 `verify-ui-smoke` 的 npm 下载缓存以 `package-lock.json` 定位，`verify-ui-smoke` 另缓存 Noto CJK 字体并在缓存命中失败时回退至系统安装；`verify-python` 分片 1 的 pip 缓存以 `companion/pcbackup/requirements-build.txt` 与 `.github/requirements-lint.txt` 定位（仅分片 1 安装并运行 Ruff，其余分片仅安装 Pillow），`verify-e2e` 与 `windows-companion-e2e` 的 pip 下载缓存以 `companion/pcbackup/requirements-build.txt` 定位；即使命中缓存，依然完整执行依赖安装、单元测试、干净打包、验签及真实 `.exe` E2E。Dependabot 提交的 Windows 构建依赖更新会始终触发 Windows 验证，自动合并也仍须等待同一 PR head 的整套 `CI` 成功。

### SDK 版本与发行检查

有比较基线时，`changes` 作业对 SDK 归档源文件、决定归档内容的构建脚本和标签下的可复用发布工作流执行版本检查。PR 以当前目标分支和检出的合并结果为准，防止并行改动重复占用相同版本。变更须同时递增 `plugin_sdk/VERSION`，版本号使用严格的三段数字格式。仅改 `COPYING.md` 也会执行这项轻量检查，因为它和 `LICENSE` 都打入 SDK。普通文档仍可跳过重作业。

完整 Linux 验证使用临时密钥构建并验签 SDK，签名前和验签后都扫描归档成员。Windows 作业额外运行 OpenSSL 查找路径兼容测试。正式发布后的标签、附件与示例插件切换顺序见[部署手册](DEPLOYMENT.md#sdk-与示例插件的发布顺序)。

### 代码规模与依赖边界门禁

`changes` 作业通过 `scripts/check_refactor_gate.py` 执行文件规模与静态依赖边界门禁；该步骤失败会阻断必需检查 `verify`。

- **基线选择与基线脚本执行**：PR 检查将 GitHub 检出的合并结果 `HEAD` 与其第一父提交 `HEAD^1` 对比；分支推送对比推送前后提交（推送到 `refactor` 时附加 `--first-parent-chain` 沿第一父链逐提交检查）。CI 一律通过 `git show "$base:scripts/check_refactor_gate.py"` 从基线提交提取脚本到临时文件并传入 `--repo "$PWD"` 执行，例外清单 `scripts/refactor_gate_exceptions.json` 同样只从基线读取，候选对门禁规则或例外清单的修改在合入后才生效。
- **门禁 PR 隔离与反自豁免**：凡修改 `scripts/check_refactor_gate.py`、`scripts/refactor_gate_exceptions.json`、`tests/test_refactor_gate.py` 或 `.github/workflows/ci.yml` 的变更，只允许同时包含上述门禁文件及 `docs/VALIDATION.md`，禁止与业务代码混提；同时拒绝在同一变更中为被修改文件新增或抬高例外限额。
- **文件规模上限与存量只减不增**：手写文件统一受 `64 KiB`（65,536 字节）限制，物理行数默认上限分别为：手写源码/样式/配置/脚本 `1,000` 行、测试（`tests/`、`demo/tests/` 或 `test_*.py` / `*.test.*` / `*.spec.*`）`800` 行、Markdown 文档 `500` 行；已登记的 Vite 构建输出、依赖锁、上游原样源码及许可证文件不计入。
  - 新增文件及默认上限内的存量文件改动后均须保持在默认上限内；存量超限文件降到默认上限以内后，永久按默认上限约束。
  - 存量超限文件按行数和字节两个维度独立判断、互不抵消：已超限的维度只减不增（不启用单次增长额度），未超限维度仍严格执行默认上限。
  - 超限文件改名或搬迁后，新路径一律按默认上限计算，不沿用旧路径预算。极少数合法例外须由维护者单独登记在 `scripts/refactor_gate_exceptions.json`（仅接受仓库相对精确路径与非空理由，禁止通配符）。
- **静态依赖边界与只减不增**：生产 Python 的 AST 静态导入与 `adapters/*/spec.json` 的 `vendorModules` 按“来源组件 → 目标模块”合并。组件内拆分、换文件或改用另一种引用方式可沿用同一条边。候选的违规边集合必须是基线的子集，不能用删除旧边抵消新增边。报错保留具体来源路径。门禁不推断动态导入。
  - Hub 核心（`hub/` 除 `hub/services/` 外）和 `plugin_sdk/` 分别计为组件，不能依赖遗留服务、具体插件或业务族。`hub/services/` 单独计为一个组件，禁止新增文件或引用插件、业务族。Hub 内仍按文件检查新增循环导入。
  - 每个 `adapters/<id>/` 只能依赖自身、公开 SDK、公共运行时、所属业务族和精确登记的 Hub 共享模块（`log_utils.py`、`http_delivery.py`、`notification_reporter.py`）。对合法插件 ID，将连字符换成下划线并加上 `xmhub_` 前缀。门禁把这种包名的导入映射回对应的 `runtime/` 子包，例如 `xmhub_115sync`。
  - `hub/download_labels.py` 定义受管下载容器的归属标签。下载器写入并核验标签，Hub 据此盘点容器，Docker 管理插件据此阻止重建升级受管容器。共享范围待维护者确认，当前仅按基线保留 `dockerctl`、`motrix` 和 `qbittorrent` 的存量边。其他插件或业务族（包括 `downloader`）新增引用仍会被拦截，已删除的边也不能重新引入。
  - `shared/plugin_runtime/` 仅可依赖自身和 Python 标准库。对仓内索引未解析的静态导入，按运行门禁的 Python 标准库顶层模块名检查，不加载待验代码。每个 `shared/plugin_families/<family>/` 仅能依赖本族、公共运行时和已登记的 Hub 共享模块。共享目录的公共包入口不得转引其他组件。
  - 族外仅登记成员可导入或随包引入该族模块。`cloudsync` 包含 `115sync` 和 `aliyundrivesync`，`downloader` 包含 `qbittorrent` 和 `motrix`，`xiaomi_account` 包含 `micloudbackup` 和 `songloft`。未登记的共享路径不开放。

### 正式发行前的验证边界

[安装包回归](../tests/test_bootstrap_release.py)使用临时密钥与示例签名目录，用于验证外层签名、归档篡改拦截、解包首装以及非本锚点签发目录的拒收。正式发版时，仍须对实际提供下载的附件按[用户验签步骤](DEPLOYMENT.md#正式安装包的分发与核对)再独立核验一遍。

需要明确区分的是，CI 中的 Windows 产物使用临时测试密钥签名，Linux 离线目录校验也允许跳过部分外部组件，因此这些结果都不能直接充当正式发行包验收。正式发版必须在待发布的确切 SHA 上完成 Linux 与 Windows 的全量验证，并对打入完整依赖的最终附件完成正式签名、完整性校验与安装后业务闭环，绝不能用其他提交的绿色结果或旧版缓存包替代；RP05、Windows 桌面与真实外部服务的实机验收要求同样按下面矩阵执行。

### RP05 实机覆盖与边界

> **维护规则**：本表按固定能力域维护当前最新结论，仅在结论或边界变化时原地替换，禁止按测试轮次新增行或在表后追加散文、列表或提交流水。单次验收经过留在对应 PR 或本机 `artifacts/`。

主要实测机型为小米 NAS RP05（ARM64），覆盖固件 `1.0.9.464` / `1.0.10.499` 及局域网浏览器、Windows 与 Android 小米智能存储客户端；底层固件约束见 [运行环境限制](RUNTIME_CONSTRAINTS.md)，池外组件权限评估见 [安全架构](SECURITY_ARCHITECTURE.md#25-最小权限与原厂兼容并重)。

| 能力域 | 当前实机已验证结论 | 已知边界与待补实测 |
| --- | --- | --- |
| Hub 安装、升级、恢复与共存 | 签名安装与修复、信任锚复用、局域网密码登录与重置（旧会话失效）、旧市场（`v1.1.0`）检查更新与一键升级、同版本部署重启后原会话重连、白名单诊断导出、普通整机重启自动恢复（含原有九款第一方插件与外源样板、固定入口、订阅源与配置）、空状态隔离首装，以及官方市场与原厂应用共存底线。 | 新版签名清单更新器在 RP05 上跨版本一键升级待验；出厂空白设备首装（含首次公钥引导与真实换钥）、完整固件 OTA 后的自动恢复仍待验证；已打开的旧 Windows 桌面会话需刷新启动清单。 |
| 自定义安装、软件源与 SDK | RP05 实机与实体手机已验第一方验签盾牌标识、默认模式拦截未签名包、root SSH 开发者模式开关边界（关闭后已启用源仍可用且可停用/移除，重新启用需授权）、外源订阅与同签升级保留固定入口、跨签拒绝与卸载后换签、实体手机经系统文件选择器手动安装作者签名包并同签覆盖升级、收到部分真实外源附件后取消下载并清理临时文件；RP05 隔离根与设备 CGI 测试环境已验未签名 WSGI 包手动预览/安装/固定与查询转发，隔离市场已验外源清单与下载超时报错清理；开发机走查已验 SDK 模板初始化、预览、打包与签名清单生成。 | 外部开发者按公开附件首次独立使用仍待验证；未签名覆盖提示样式等尚未在小米原生客户端走通的手动安装交互仍待补测；默认卸载会移除固定图标，重装后需重新固定。 |
| 原生入口与多端壳 | Windows 与 Android 小米客户端可从原厂市场进入社区市场，固定/取消固定插件图标并首击直达工作台，社区市场及已固定插件在手机端归入「应用市场」栏目且原厂卸载操作被服务端拦截；Android 客户端手动安装可呼出系统文件选择器选取 `.mihub`；局域网浏览器登录、图标与导航正常。 | 原厂影视仅验证打开界面，中枢网关与 IPC 转存仅核对注册状态。 |
| 设备管家（devicemanager） | SMART 与 24 小时趋势、机械硬盘休眠保护（界面「本次未唤醒」反馈）、UPS 策略状态、局域网换绑 Windows 只读断电监测授权、短时断电约 23 秒后固件进入存储 `sleep`（Linux 仍在线，Windows 同窗在原厂 400 下逐秒倒计时，复电恢复 `wake`）。 | 断电短测均在 300 秒内复电，UPS 续航、长断电下插件最终关机与原厂整机关机行为仍待验证；硬盘休眠保护未独立测量物理电源状态。 |
| Docker 控制台（dockerctl） | 卷与 bridge 网络创建/删除及受保护资源拦截、镜像拉取与终态停询、早期宿主权限申请/批准/撤销、默认经镜像源下载 Compose 并过摘要校验。 | 新版宿主权限申请与撤销流程仍待实机验证；自定义非官方 Compose 引擎的授权安装、探测与撤权暂缓；完整操作历史与时间边界由本地集成测试覆盖。 |
| 下载器（motrix / qbittorrent） | 建单、暂停、恢复、完成，Motrix HTTPS 直链与 qBittorrent HTTPS Web Seed 种子写盘逐字节一致；目录权限 `0770`，文件属主归机主 UID/GID，SMB 与小米客户端均可打开和删除。 | qBittorrent 公共 Tracker 与 DHT 外部网络条件未实测；部分出网验证使用受控容器 NAT。 |
| 云盘同步（115sync / aliyundrivesync） | 工作台状态展示与无效 App ID 拦截。 | 真实账号扫码授权、上传、下载与断点恢复暂缓（待取得对应开放平台 App ID）。 |
| WebDAV 文件桥（webdav） | 远程连接原位改名或改密码保留任务。ARM64 `rclone` 传输及机主文件属主已验；个人 OneDrive 单文件经 NAS 下载、HTTPS 共享及 Range 读取，内容一致。局域网只读限制、读写上传、改名、删除及服务重启后证书信任已验。随包 ARM64 frpc 经真机回环 frps 转发后，客户端鉴权、TLS 和 Range 读取已验。 | 真实 DDNS 账号、运营商入站及播放器蜂窝拖动待验。OpenList 已用 Local 驱动离线联测；各家挂载云盘及其他原生网盘真实账号待验。 |
| 摄像头录像（nvr） | 签名安装、带音轨 RTSP 合成流预录与延时停录封口解码；局域网面板与 Windows 官方客户端已验证录像回放与下载，实体手机已验证历史时间选择、回放、蜂窝网络下载保存、切网恢复及媒体会话到期续签（详见 [NVR 契约](NVR_API_CONTRACT.md)）。 | 真实监控现场的长期运动检测误报率仍待标注。 |
| 小爱点歌台（songloft） | RP05 已验证旧曲库迁移、多音乐源扫描、默认排除视频，以及歌单排序在引擎重启后保留。L06A 通过小米云音乐接口及原生 DLNA 播放本地歌曲时，支持播放中前后定位。暂停拖动时由 NAS 记录续播位置，音箱保持暂停，点继续后从最后一次选定的位置起播。默认云配置下，音箱保留整曲时长，点歌台可读回音箱的实际位置。两种路径交付的 5.1 FLAC 立体声混音与原曲标准混音逐样本一致。同一台单音箱 L06A 在小米云与 DLNA 间切换时，仅查看另一侧标签页不打断当前播放，状态区会提示对方正在播放的曲目并支持跳转查看；另一侧正在播放时发起点播会先返回确认拦截，确认接管后退出旧队列并消除空闲云端误报，另一侧处于暂停态时起播会静默交接。点歌服务禁用外网且未绑定账号时，可扫描曲库、发现音箱，关闭控制页面后仍能连播。 | 云端整曲定位的型号、媒体和设置范围见[小爱点歌台说明](../adapters/songloft/README.md#小米云)。DLNA 需音箱已配网并开启该功能，且局域网持续可用。跨模式队列交接依赖小米云提供的音箱硬件地址及 NAS 同局域网邻居表匹配，跨路由环境及多音箱组不做猜测性匹配。整户断网、其他音箱型号、其他需转码的格式及整机重启恢复待验。 |
| PC 增量备份与 Windows 伴侣（pcbackup） | 工作台随包签名清单下载正式便携包并验签、SmartScreen 首次启动、协议注册与网页冷启动/托盘唤回、注销重登后登录自启；多目录配对、首次同步、重复扫描零传输、增量与断点续传、中文及空格路径在 Windows 与 SMB 逐字节一致；上传期间 Windows SMB 默认视图与小米 Windows 客户端默认列表均不显示暂存目录，SMB 强制显示隐藏项可见目录名但列举内容被拒绝，提交后清理。 | 上传期间小米手机文件列表的显示表现仍待实测；从网页协议唤回已运行伴侣窗口待顺带复核。 |
| 小米云备份（micloudbackup） | RP05 签名安装与无损升级，以及小米账号短信与设备六位码登录已验证。 | 账号密码登录的设备推送确认、图形验证码交互、全部七类真实云端备份任务（相册、录音、云盘、笔记、通讯录、短信、通话记录，含无显式结束标志的短信空页哨兵及多页边界）、MiPush 实时触发及整机重启恢复仍待 RP05 与真实账号实机验证（七类任务与校验补拉当前由离线测试覆盖）。原位重建在已发布的 `1.0.0` 中未提供工作台入口；当前源码已接入工作台，真实账号与 RP05 验收另待补测（详见 [小米云备份契约](MICLOUDBACKUP_API_CONTRACT.md) 与 [重建说明](MICLOUDBACKUP_REBUILD.md)）。 |

---

## 2. 功能完成分级与 PR 交付门槛

仓库按以下 4 个递增级别标定交付状态，**严禁以低级别结果冒充高级别验收**：

| 交付级别 | 准确含义 | 准入红线 |
| :--- | :--- | :--- |
| **`WIP / 部分实现`** | 仅完成局部接口、基础结构或脚手架，尚不能支撑完整用户主路径 | 禁止宣称“已完成”；若合并入主干，界面必须如实提示未完善/仅预览状态，不得放假按钮。 |
| **`离线联调闭环`** | 正式构建前端连接真实后端逻辑，完成核心操作、持久化与异常反馈校验 | 常规功能与局部修复合入主干的最低门槛；若使用模拟固件或模拟账户，必须逐项写出边界。 |
| **`发行产物闭环`** | 脱离源码目录与开发机隐式条件，通过正式构建与安装部署流程在洁净或等效环境中重新完成用户业务闭环 | **新增完整用户功能**以及涉及打包格式、安装器、服务自启或运行时形态变更时必须达到此级别；须从安装后的产物重新完成相关用户业务路径（仅安装、恢复、启动成功或页面可访问不能替代业务结果验证），不得依赖开发服务器、未声明运行依赖或隐藏环境变量。 |
| **`实机验收通过`** | 在真实 RP05（标准固件及小米客户端）或真实外部服务环境下跑通业务 | 真机发布与日常自用的最终准入线；未经机主授权实测绝不能填写此项。 |

### PR 合并门槛与证据规则

单次验收的过程、命令输出、采样、JSON、日志和截图保留在对应 PR（或本机忽略的 `artifacts/`、CI 构件）中；长期文档仅在结论或边界变化时原地更新，不得按轮次追加。后续回归确需读取的最小脱敏样本可随测试保留。

- **合并门槛与完整交付门槛分别判断**：一般开发与局部修复达到「离线联调闭环」即可提交合并（阶段性重构或基础设施调整允许以明确标识的「WIP / 部分实现」合入）；但**向用户宣称新增完整功能已交付时，原则上须具备对应的「发行产物闭环」证据**，局部修复可复用相关契约与运行条件未发生影响性变化的既有证据，宣称实机可用则必须具备对应真机或外部服务的「实机验收通过」证据。
- **反自证式测试与环境隔离**：Node.js、npm、Pillow、测试脚本及开发环境变量只允许留在开发与构建机，严禁依赖开发机条件去证明 NAS 发行物可用；同样不得以“后端 API 返回 200”“Mock 返回成功”“仅检查文件打包存在”代替真实功能验证。
- **先验收后缩减的禁令**：不得按半成品代码的现状去反向削减既定的产品验收标准，也不得为了跑绿测试删掉有效安全断言或将核心校验 Mock 成固定成功；历史文档若宣称某功能完成但实际缺用户入口或业务闭环，须如实降级标注。

---

## 3. 测试维护与反测试臃肿纪律

1. **只测真实改动与回归风险**：重点围绕实际修改路径、用户主路径和已知回归点做验证，不为假想中的极小概率边缘情况无限铺测试。
2. **修 Bug 优先复用已有测试**：缺陷修复优先复用既有测试模块、共享夹具或参数化用例；只有在独立公开行为或合并测试会明显破坏可读性时才新增测试，严禁为刷覆盖率或凑测试数写碎片单测。
3. **不靠指标或实现细节卡人**：审阅方提出新增永久测试时，应指明受保护的用户/安全契约及现有测试的缺口；开发方有权依据本规范拒绝低价值加测要求，但不能以此回避核心功能或安全回归验证。
4. **控制单个测试文件体积**：当测试文件膨胀（参考线约 `800` 行）或出现大量重复构建夹具时，优先抽象清理旧脆性用例；**清理废弃功能时必须同步删除相关死测试，不保留 `skip` 占位**。
5. **按变更类型选择最小必跑检查**：

| 变更范围 | 必要验证内容 |
| :--- | :--- |
| 文档与说明 | 相对链接可达性、`git diff --check`、与现状一致性；不补无意义程序测试 |
| 打包与目录签名 | `scripts/verify_release.py` 验签与隐私扫描、安装器接纳检查，以及脱离源码目录部署并实际启动后重新走通相关用户业务闭环（仅安装、恢复、启动成功或页面可访问不能替代业务结果验证） |
| 注册表与原生入口 | 不误删官方/未知条目、ID 冲突明确拒收、读写加锁保护；独立原生入口改动后在 RP05 复核 |
| 生命周期与清理 | 安装/升级/默认保留数据卸载、显式 `--clean-config` / `--clean-all`（含引擎容器占用拦截与防符号链接越权）、重启不复活已卸载插件 |
| 安全与路径权限 | 认证、CSRF、路径/符号链接逃逸拦截与二次确认；涉及 `/nas/pool0` 属主变更须核对 `RUNTIME_CONSTRAINTS.md` |
| PC 备份 | Linux 端安装 + `repair` 后走 `scripts/e2e_installed_pcbackup.py`（TLS + Unix Socket + 伴侣 CLI 同步/续传/读回）；Windows 端跑 CI `windows-companion-e2e` 独立 `.exe` E2E |
| 下载与同步 | WebDAV / 云盘 / 下载器验证真实单任务建单、暂停恢复、正确写盘及异常反馈，不拿接口 HTTP 200 代替成功 |
| 前端与界面 | `tests/test_frontend_build_gate.py` 执行 `npm run test:unit` 与 `npm run build`，核对构建产物。涉及交互时检查目标客户端主流程及窄屏折行；合并前须同步复查 `demo/` 样式导入、Mock 契约与新增链接可达性（或合理拦截），运行 `npm run typecheck:demo && npm run build:demo && npm run test:demo`（清单见 [`FRONTEND_STACK.md`](FRONTEND_STACK.md#演示站同步与复查清单)） |

---

## 4. 共存底线与 PR 交付声明格式

每次真机验证须一并确认以下共存结果未受损：**官方市场与原厂应用可正常打开、社区市场与各第一方插件可用、卸载单款不影响其余应用与用户数据、重启恢复后已卸载项不复活**（常规重启通过不代表已过 OTA 验收）。

所有功能及缺陷修复类 PR 结尾须附带脱敏、可核对的**四项交付声明**（严禁在日志或说明中暴露真实账号、公网 IP、私钥、Token、Cookie 或私人文件路径）：

1. **当前交付级别**：`WIP / 部分实现`、`离线联调闭环`、`发行产物闭环` 或 `实机验收通过`（按模块或端别分开注明，不以局部最高级替代全局）。
2. **用户操作入口、路径与最终可观察结果**：说明用户从哪个界面或命令进入、执行了什么动作、在页面或 NAS 磁盘上观察到何种真实结果。
3. **Mock、跳过与绕过范围**：逐项标明离线或脚本中替代、跳过了哪些真实环境依赖。
4. **运行前置依赖与未闭环项**：仍依赖什么前置服务/硬件/账号，或还有哪部分真机/OTA 场景待验（无则写“无”）。
