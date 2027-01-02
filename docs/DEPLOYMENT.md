# 部署、升级与回退指南

本文说明发行目录的打包校验、NAS 上的一键部署/升级/修复/卸载命令，以及出错回退与数据保留规则。执行部署、升级或清理前，建议先核对设备环境并备份重要配置。

> 各固件的安装、重启及 OTA 验收范围见[验证基线](VALIDATION.md)。

## 打包与离线构建目录

自建目录时，在装有 Python 3.12 或更高版本与 OpenSSL 的开发机上执行以下命令。签名私钥应保存在仓库、输出目录和 NAS 之外，可用各脚本的 `--help` 查看全部参数。

```powershell
# 1. 构建机需安装 Pillow 校验图标尺寸与格式
python -m pip install Pillow

# 2. 完整构建需要 Git 和 Go 1.26.2，请将两者加入 PATH
# 默认下载 WebDAV 外部程序，构建 NVR 与 Songloft ARM64 引擎并适配 MIoT 包
python -X utf8 scripts/build_catalog.py --output artifacts/catalog

# 3. 校验完整性、分离签名、SHA256SUMS.txt 与隐私边界，生成 verification.json
python -X utf8 scripts/verify_release.py --catalog-dir artifacts/catalog
```

- **构建密钥**：优先使用 `--signing-key <path>`，其次使用环境变量 `XMHUB_SIGNING_KEY`。指定的文件必须已存在，除非同时加 `--create-key`。两者均省略时，首次构建会在 `~/.config/xiaomi-nas-plugin-hub/signing-key.pem` 创建 P-256 开发私钥，后续构建沿用该密钥。私钥须位于仓库和输出目录之外。构建结果会显示所用私钥路径及公钥的 DER SHA-256 指纹。
- **离线构建与测试**：离线构建正式 WebDAV 包时，通过 `--rclone-bin <path>` 传入 Linux ARM64 的 `rclone` 可执行文件，并将环境变量 `WEBDAV_FRP_ARCHIVE` 指向官方 `frp_0.67.0_linux_arm64.tar.gz`。构建器会校验两个程序及 frp 压缩包的 SHA-256。离线契约测试可使用 `--allow-missing-rclone` 跳过这些外部程序，产物仅供测试。
- **小爱点歌台**：从源码构建 [Songloft](../adapters/songloft/licenses/BUILD.md) 时使用 `PATH` 中的 `go`，`NVR_GO_BINARY` 仅对 NVR 生效。离线正式构建可用 `--songloft-assets <目录>` 提供已锁定的 `songloft-hub-arm64` 和上游原包 `miot.jsplugin.zip`。仅做离线契约测试时，构建和校验都要加 `--allow-missing-songloft`，完整命令见[贡献指南](../CONTRIBUTING.md#常用开发与检查命令)。
- **随包 `rclone` 分发合规要求**：正式发布含 `rclone` 的 WebDAV 包时，二进制内置在插件的 `bin/rclone`，许可与源码声明文件随包置于插件 `licenses/` 目录下，发布方须在下载页旁一并提供 [`RCLONE-NOTICE.txt`](../adapters/webdav/licenses/RCLONE-NOTICE.txt)、[`RCLONE-DEPENDENCIES.txt`](../adapters/webdav/licenses/RCLONE-DEPENDENCIES.txt) 与 [`RCLONE-SOURCE-NOTICES.txt`](../adapters/webdav/licenses/RCLONE-SOURCE-NOTICES.txt)，确保持续提供对应源码及镜像下载途径。

NVR 默认使用 [`scripts/build_nvr_engine.py`](../scripts/build_nvr_engine.py) 从固定官方源码与仓内补丁构建 `v0.15.0-hub.11`，要求精确 Go 1.26.2；编译结果必须匹配发行清单中的 SHA-256，也可复用已核对摘要的构建缓存。完整命令和源码范围见[引擎重建说明](../adapters/nvr/patches/README.md)。使用预先构建的 Linux ARM64 成品时传入 `--mibee-nvr-bin <path>`，仍会校验同一摘要；未修改的官方发行二进制不满足当前 pin。

[运动检测离线评测工具](../scripts/nvr-motion-eval/README.md)供开发者在 Windows 或 Linux 上按需运行。市场构建和部署只打包正式 Go 检测器，ViBe、评测程序及其编译工具均留在开发机。

包内包含引擎构建能力记录、源补丁、重建脚本和[引擎声明](../adapters/nvr/licenses/MIBEE-NVR-NOTICE.txt)，正式验签同时检查对应关系。引擎运行管理 API 与录制进程，工作台使用插件自带前端；管理器为标记的源码构建显式设置 `NVR_ALLOW_EMPTY_UI=1`，不依赖上游 Web UI。离线契约测试可在构建与验签时传入 `--allow-missing-mibee-nvr`，现有 CI 的离线目录验证继续使用该选项；其产物不构成完整 NVR 发行包。

## 正式安装包的分发与核对

正式版通过[项目 GitHub Releases](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases) 按版本发布。自 [v1.1.0](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/tag/v1.1.0) 起，Hub 安装包、业务插件目录与 Windows 伴侣统一采用项目长期 P-256 发行密钥签名；首次安装指南中固定了该发行公钥的 DER SHA-256 指纹。初次使用时的信任依据来自获取该指南的正式渠道，需要额外确认时也可通过独立渠道向维护者核对指纹。

**首次安装者**推荐直接按[首次安装指南](INSTALL.md#1-一键在线安装)运行一键引导脚本 `install.sh`：脚本内置与 `.github/release-signing.pub` 一致的官方发行公钥及指纹，会自动择优拉取稳定版清单与 `xmhub-bootstrap.tar.gz`，核验字节数、SHA-256 摘要和分离签名后再调用包内安装器。若希望离线手工安装或先在可信电脑上完成验签解包，则请遵循[离线安装与手工核验签名](INSTALL.md#离线安装与手工核验签名)获取成对附件与发行公钥，再上传到 NAS 执行 `deploy.sh`。

Hub 安装包的外层签名覆盖安装器、Hub 运行时以及随包的市场索引（含签名清单与图标）。业务插件均按需下载，首次安装时以安装包内置的发行公钥指纹为准，已有设备则继续沿用本机已固定的公钥。

第三方软件源的订阅、停用与自建发布方法见[插件软件源](PLUGIN_SOURCES.md)。

### 维护者发布 Hub、插件、SDK 或伴侣

早期联合 Release 及历史单插件 Release 中的签名附件仍可从对应标签获取；精简发版流程后，市场会统一根据在线签名清单中各插件记录的标签按需拉取安装。

当新版 Hub 依赖某款第一方插件同步更新时，应先发布对应插件并核对公开签名清单已生效后再发布 Hub，以确保 Hub 安装包随带的清单同步包含新版插件；若同一源码提交附带 `docs/releases/<标签>.md`（如 [`v1.6.1.md`](releases/v1.6.1.md)、[`sdk-v1.6.1.md`](releases/sdk-v1.6.1.md) 或 [`plugin-nvr-v0.1.2.md`](releases/plugin-nvr-v0.1.2.md)），发行流程会自动将其附入对应 Release 的版本说明中。

所有正式发行均通过 GitHub 的 **Actions → Release → Run workflow**（选择 `main`）统一完成。默认以演练模式运行，使用临时密钥构建并校验对应产物（可从运行详情页下载试跑产出）；勾选 `publish` 后才执行正式发布，调用受保护 `release` 环境内的 `XMHUB_RELEASE_SIGNING_KEY` 完成签名，并在公开附件后立即匿名回读校验。[Actions 发版工作流](../.github/workflows/release.yml)

- **Hub（`hub`）**：使用 `vX.Y.Z` 标签并保留仓库 `Latest` 标记，Release 页面仅上传 `xmhub-bootstrap.tar.gz` 与 `xmhub-bootstrap.tar.gz.sig` 两个附件。在线更新器读取的 `hub-release.json` 与 `hub-release.json.sig` 仅在工作流内部传递并写入 `hub-stable` 分支，不再重复挂到 Release 附件；若某个已发布版本存在较大兼容变化或临时缺陷，维护者可在签名清单中设置 `autoUpdate: false` 以关闭自动更新（保留手动更新），或设置 `suppressUpdate: true` 完全停止在线推送，此时用户仅能从 GitHub Release 手动下载部署。Hub 安装包随附已签名的市场清单与图标（若远端尚无 `catalog` 分支则附空签名清单）。
- **第一方插件（`plugins-changed` 或单个插件 ID）**：选择 `plugins-changed` 会自动对比 `adapters/*/spec.json` 与当前 `catalog` 分支，一次批量构建并发布所有版本有更新（或更新策略字段有变化）的插件；也可以直接选择单个插件 ID 独立发版。所有第一方插件统一归集到固定的滚动 Release（标签 `plugins`），不再为每个插件版本新建独立的 `plugin-<id>-v<version>` Git 标签或 Release。Actions 验签并确认附件可匿名下载后，才会将新版条目与图标合并推进 `catalog` 分支，并自动清理第 3 老及更早的 `.mihub` 附件（每款插件始终保留当前上架版及最近 2 个版本）。`plugins` 正文表格会自动维护各插件的当前版本、源码提交链接、许可说明及本次更新说明；同样支持通过 `autoUpdate: false` 禁止自动更新，或通过 `suppressUpdate: true` 完全停止在线安装与更新推送。
- **开发者 SDK（`plugin-sdk`）**：独立读取 `plugin_sdk/VERSION` 并使用 `sdk-vX.Y.Z` 标签，仅在 SDK 有改动时按需发版，Release 仅包含 `xmhub-plugin-<version>.pyz` 与 `xmhub-plugin-<version>.pyz.sig` 两个附件。[SDK 下载与验签](EXTENSION_DEVELOPMENT.md#获取-sdk)
- **Windows 伴侣（`windows-companion`）**：使用 `companion-v<版本>` 标签，Release 仅上传便携 ZIP 与对应的 `.sig` 分离签名两个附件，不抢占仓库 `Latest`；用于更新 `adapters/pcbackup/companion-release.json` 的清单文件仍会随 Actions 运行产物（artifact）保留供维护者下载回填。

GitHub Release 页面会列出各上传附件的 SHA-256 摘要，并自动为对应标签生成仓库源码归档；镜像用户也可从发行说明中的源码链接取得对应版本的前端、插件、Windows 伴侣源码、依赖锁文件、构建脚本与补丁。各组件固定上游源码、重建及重链接说明均随附于组件文档中，正式发布前请务必以接收者身份核实链接和匿名下载权限。[授权范围](../COPYING.md) · [组件再分发说明](UPSTREAMS.md)

勾选 `publish` 正式构建出的安装包（`xmhub-bootstrap.tar.gz`、第一方插件 `.mihub`、独立 SDK `.pyz` 与 Windows 伴侣便携 ZIP）还会由 GitHub Actions 签发 SLSA Build Provenance Attestation，并托管在仓库的 **Actions → Attestations** 页面中，不会向 Release 增加额外附件（演练运行、纯复用旧附件及纯策略更新不签发新的构建证明）。NAS 端与安装脚本继续离线校验官方 P-256 分离签名；需要额外核验供应链构建出处时，可在装有 GitHub CLI 的电脑上执行 `gh attestation verify <文件> -R zhao0349/xiaomi-nas-plugin-hub`。

#### SDK 与示例插件的发布顺序

1. 将 SDK 的打包输入、脚手架模板、[可复用工作流](../.github/workflows/publish-extension.yml)和 `plugin_sdk/VERSION` 的递增一起合入 `main`。SDK 和 Hub 的版本独立。选择 `plugin-sdk` 先演练，检查版本查询和两个模板的 `init`、`check`，无需预先创建标签。
2. 演练通过后在同一提交上执行正式发布。流程会核对远端 `sdk-vX.Y.Z` 标签指向当前提交，确认该标签下的工作流可复用，再公开并回读签名附件。若标签已指向其他提交，请递增版本，不能移动旧标签。
3. 切换示例仓库前还要独立验证。以下命令在 Hub 仓库运行，以当前 SDK 1.6.6 为例，检查远端标签中的文件，下载并验签同版附件。版本输出必须与标签相同。

   ```sh
   git fetch --no-tags origin refs/tags/sdk-v1.6.6
   git show FETCH_HEAD:.github/workflows/publish-extension.yml
   python scripts/download_plugin_sdk.py 1.6.6 --output ../xmhub-plugin.pyz
   python ../xmhub-plugin.pyz --version
   ```

4. 确认标签里的 `workflow_call` 接受 `sdk_version` 和 `PLUGIN_SOURCE_SIGNING_KEY`，再合入[便笺](https://github.com/zhao0349/xmhub-quicknote)和[录像容量计算器](https://github.com/zhao0349/xmhub-storage-calculator)的工作流改动。每个插件要用各自的软件源密钥和新插件版本[独立发布](EXTENSION_DEVELOPMENT.md#从-github-actions-发布单个插件)。此前请保留既有发布入口，SDK 1.6.1 仍支持手动打包和生成清单。

### 同步发行产物到 CNB 与动态加速源维护

GitHub 正式发布完成后，[CNB 镜像触发工作流](../.github/workflows/mirror-cnb.yml) 采用**GitHub 轻量触发 → CNB 云原生构建主动拉取 → 腾讯云内网直传附件与分支推进**的全闭环架构：

1. **轻量触发与清单传递**：当 `Release` 或加速前缀热更新工作流 `Update catalog mirrors` 成功完成时，[CNB 构建触发脚本](../scripts/trigger_cnb_mirror.py) 使用 GitHub `cnb-mirror` 环境中的 `CNB_TRIGGER_TOKEN` 调用 `POST /-/build/start`（事件为 `api_trigger_mirror`）拉起 CNB 流水线，并通过 gzip 压缩环境变量传递精简 Release 元数据清单以避开匿名 API 限流，随后轻轮询构建状态（项目签名私钥始终不离开 GitHub 原发行环境）。
2. **CNB 云原生构建主动拉取与内网直传**：运行在腾讯云内网的 [`.cnb.yml`](../.cnb.yml) 流水线使用 CNB 自动注入的 `CNB_TOKEN`，执行自包含的[CNB 镜像同步脚本](../scripts/cnb_mirror_sync.py)（不依赖 `hub/` 模块）：先按「GitHub 原链直连优先，失败时回退公共 GitHub 加速前缀」的方式并发分片拉取缺失的 Release 附件并核验精确字节数与 SHA-256，再经 CNB OpenAPI 预签名 URL 与腾讯云内网直传并确认永久落库（`ttl=0`）。
3. **离线验签与精简镜像推送**：同步脚本使用 CNB 仓库内固定的发行公钥 `.github/release-signing.pub`（按指纹校验）离线验证 `catalog` 与 `hub-stable` 分支签名及图标摘要，在确认 CNB Release 附件全部就绪后，按 `catalog` → `hub-stable` → `main` 的顺序推送分支；其中 CNB `main` 为精简镜像，仅保留带下载提示的 `README.md`、一键安装脚本 `install.sh`、许可证文件、`.cnb.yml`、发行公钥与同步脚本，源码浏览与问题反馈仍统一指回 GitHub。

环境配置与首次初始化说明：

- **GitHub `cnb-mirror` 环境（限制仅 `main` 分支部署）**：配置拥有目标 CNB 仓库 `repo-cnb-trigger:rw`（及等待结果所需的 `repo-cnb-detail:r`）权限的访问令牌 `CNB_TRIGGER_TOKEN`，以及可选环境变量 `XMHUB_GITHUB_MIRRORS` 为 CNB 拉取 GitHub 提供额外 HTTPS 加速前缀兜底。CNB 侧无需额外配置私人密钥。
- **首次冷启动初始化 CNB 仓库**：如果目标 CNB 仓库（`zhao0349/xiaomi-nas-plugin-hub`）尚为空仓库且尚未建立 `main` 分支，可先在本地带 Git 检出目录运行一次初始化命令推送精简 `main`，使 CNB 识别 `.cnb.yml`：
  ```sh
  CNB_TOKEN=<拥有仓库写权限的令牌> python3 scripts/cnb_mirror_sync.py bootstrap-main
  ```
- **手动触发镜像同步**：可在 **Actions → Mirror releases to CNB → Run workflow** 选择 `main`，按需填写目标标签（留空同步全部已公开发行版）、是否等待构建完成（`wait`）及是否强制重传校验（`force`）；也可直接在 CNB 仓库界面通过 `web_trigger` 手动拉起同步。
- **动态更新备用 GitHub 加速前缀**：内置第一方源会在已签名的 `catalog.json` 顶层 `githubMirrors` 字段下发 0 至 3 个公共 HTTPS 加速前缀（默认预置 `https://ghfast.top`、`https://gh-proxy.org`、`https://hk.gh-proxy.org`），供 NAS 并发探测插件 `.mihub`、图标、清单以及 Hub 本体更新包与签名（`hub-release.json` 保持字段白名单不变，以兼容 `1.3.4` 及更早存量设备）。当某个公益前缀失效或需要增删时，无需发布新版插件，只需在 **Actions → Update catalog mirrors → Run workflow** 选择 `main` 并输入逗号或空格分隔的前缀列表即可热更新重签 `catalog` 并自动同步至 CNB（留空则清空备用加速列表）。

此外，GitHub 或 CNB 下载页展示的 **Latest** 徽标均不参与新版 Hub 与插件的版本判断；第一方业务插件只以已验签 `catalog.json` 为准，Hub 本体更新只以已验签 `hub-release.json` 为准。

## 部署前检查

1. 核对设备型号、固件版本、架构（RP05 为 ARM64/`aarch64`）、SSH、`docker` 与 `/data` 剩余空间。
2. 只读盘点当前已安装插件、占用端口、Nginx 与 systemd 配置及已有恢复脚本；在本地或私有位置留存配置备份，切勿放入 Git 仓库。
3. 正式包按[分发与核对步骤](#正式安装包的分发与核对)验签后再执行安装器。自建时，将同一版本的 `hub/`、`scripts/deploy.sh`、`adapters/hub-store/`、`adapters/hub-restore/` 和已验签的 `catalog/` 按原目录结构传到 NAS 的部署目录。

## 一键部署、日常维护与卸载

日常运维既可使用在线一键引导 [`install.sh`](../install.sh)（自动识别版本差异并在已装同版本时提示修复），也可直接调用部署目录内的 POSIX Shell 包装脚本 [`scripts/deploy.sh`](../scripts/deploy.sh)（内部转发至 [`hub/deploy.py`](../hub/deploy.py)）。`deploy.sh` 在省略 `--user-id` 时会自动探测 `/data/plugin/plugin-hub/native-access.json` 与 `/data/plugin/u*.list`（多账号时交互选择），`install` / `upgrade` 省略 `--catalog` 时会默认使用同级 `./catalog` 目录；此外工具支持 `--json` 结构化输出，传入非 `/` 的 `--root <dir>` 时会自动禁用宿主机 `systemctl`/`nginx` 方便隔离演练，执行过程受 `/run/lock/xiaomi-plugin-hub-deploy.lock` 排他保护（并发碰撞返回退出码 `2`）。

### 1. 只读预检（不写入设备）
```sh
sh scripts/deploy.sh preflight
# 或显式指定机主账号：
sh scripts/deploy.sh preflight --user-id u10001
```

### 2. 首次安装与信任锚

设备上尚无信任锚时，`install` 按以下顺序选择验签公钥，完整校验目录后才将公钥固定到 `/data/plugin/plugin-hub/trusted-repository-public.pem`。

1. 指定 `--trusted-public-key <目录外可信PEM路径>` 或 `--public-key-sha256 <64位十六进制指纹>` 时，以机主从可信渠道取得的公钥或指纹为准。
2. 对自己构建并上传的目录，可显式加 `--trust-catalog-key` 采信其中的 `repository-public.pem`。此开关与前两种参数互斥。
3. 省略上述参数时，发行包内的安装器使用打包时固定的指纹核对目录公钥。指纹不符即以 `TRUST_ANCHOR_FINGERPRINT_MISMATCH` 停止。开发树的模板为空，直接从源码安装时须显式指定信任来源，否则返回 `TRUST_SOURCE_REQUIRED`。

内置指纹来自安装器，请从可信渠道获取部署脚本。若安装器与目录均从同一来源取得，两者的可信度都取决于该来源。

```sh
OWNER_ID='u10001'
CATALOG='/path/to/catalog'

# 自建目录，先预演，再安装
sh scripts/deploy.sh install --user-id "$OWNER_ID" --catalog "$CATALOG" --trust-catalog-key --dry-run
sh scripts/deploy.sh install --user-id "$OWNER_ID" --catalog "$CATALOG" --trust-catalog-key

# 正式 Release 已内置官方公钥指纹时，进入解包目录可直接省略 --user-id 与 --catalog
sh scripts/deploy.sh install
# 或显式指定账号与目录：
sh scripts/deploy.sh install --user-id "$OWNER_ID" --catalog "$CATALOG"
```

- **局域网管理密码设置**：在交互式 root SSH 终端正式安装时，脚本会隐藏提示输入两次至少 12 个字符的局域网管理密码；若长度不足或两次输入不一致，可直接在当前终端重新输入（最多 5 次）而不会中断安装。自动化无交互安装可通过 `--lan-password-stdin` 从标准输入传入单行密码（`--dry-run` 会跳过此步骤）。如果设备上已有有效密码，后续重复安装、升级或修复都会保留原密码不变；安装成功后会直接打印探测到的局域网访问地址与本机 `lan-cert.pem` 指纹。
- **登录、改密与异常重设**：安装后用同局域网浏览器访问 `https://<NAS-IP>:18443`，输入机主账号 ID 和密码登录；如需修改密码，可在已登录页面右上角菜单点「重置密码」（新写入的记录带校验和，保存后其余局域网会话自动失效）。万一密码文件损坏或缺失，首页会直接展示相同的设密表单，首位通过该表单成功设密的局域网访问者将取得机主访问权（若存储暂时只读不可写，系统会报错并保护既有文件不被覆盖）。

### 3. 升级、修复、换钥与受控卸载

- **日常升级**（保留所有已安装插件、配置、状态、原生投影与既有信任锚）：
  从市场右上角菜单打开「关于」点击「检查更新」，NAS 会并发向 CNB 镜像、已签名的动态 GitHub 加速前缀以及 GitHub 原链拉取 Hub 稳定版清单与签名，并用本机固定的发行公钥核验，优先采用版本更新（版本相同时采用响应更快）的源。只要清单版本高于本机当前版本且未被标记为暂停在线推送，界面就会提供「一键安装」：开始更新前系统会再次核对清单版本与精确标签下载地址，下载时并发试读各候选源的前段样本并自动切到更快的下载源，如遇网络异常、持续低速卡顿或大小、SHA-256 摘要及分离签名校验失败，则自动回退到其余候选源完成更新，并在重启服务后在「关于」页面核对新版本；若所有官方源都暂无稳定版清单会明确提示，联网或验签异常则会提示重试。

  在「关于」弹窗的更新区域下方还可以按需开启「自动更新 Hub」或「自动更新插件」（两个开关均默认关闭）。开启后，系统会每隔 12 至 24 小时随机检查一次签名清单，并结合历史使用习惯与系统及各插件 `/healthz` 的实时空闲状态，在不打断机主浏览、播放或传输的前提下自动完成更新；同时可在底部展开详细信息，查看识别到的偏好空闲时段及最近自动更新记录。如果同时发现 Hub 与插件更新，Hub 会优先完成自身升级后再于空闲窗口内逐个更新插件；对同一版本连续失败 3 次后会自动暂停重试，待上游发布新版或机主手动检查更新后恢复。

  如果是早期尚未内置「关于」入口的市场，或需在离线环境下升级，请把已验签的新版部署目录（包含 `hub/`、`adapters/hub-store/`、`adapters/hub-restore/`、`scripts/deploy.sh` 与同版 `catalog/`）上传到 NAS 后，**进入新版目录执行**：
  ```sh
  cd /tmp/xmhub-deploy-new
  sh scripts/deploy.sh upgrade --user-id u10001 --catalog /tmp/xmhub-deploy-new/catalog
  ```
  已有信任锚的设备会沿用本机保存的公钥验签，即使新版安装器内置了另一枚官方指纹也可平滑升级；使用自建目录重复 `install --trust-catalog-key` 时，公钥一致会直接复用锚点，不一致则返回 `TRUST_ANCHOR_MISMATCH`；若旧设备尚未记录任何信任锚，`upgrade` 会提示 `TRUST_ANCHOR_MISSING`，需先按上面的首次安装流程固定公钥。

  Hub 升级本身不会改动已装插件的运行版本；第一方业务插件由市场并发核对 CNB 镜像、动态下发的 GitHub 加速前缀与 GitHub `catalog` 分支上的签名清单（优先采用较新版本，外部源插件仍只按各自绑定的软件源查询），并在卡片点击「安装」或「更新」后对第一方插件并发试读 CNB 镜像、动态加速前缀与 GitHub Release 以自动选用更快的源下载、在断流、持续低速或校验异常时自动回退，最后完成验签并部署（下载阶段支持确认取消，进入安装后须等待完成）。命令行也可在 `/data/plugin/plugin-hub/current/` 下运行 `python3 -m hub.cli --user-id "$OWNER_ID" install <插件 ID>`，装完后核对版本号与服务状态即可。

  115 云备份和阿里云盘备份从 `0.1.14` 起使用增量账本日志。需要保留断点时，请勿强制安装仅识别账本快照的旧版，详见[云盘同步的升级与回退](CLOUDSYNC_API_CONTRACT.md#升级与回退)。

  若 NAS 暂无法直接连通 Release，可在联网设备上下载对应插件的 `.mihub`，到市场右上角的「自定义安装 → 手动安装」上传；仓内第一方签名包即使关闭开发者模式也可直接安装。Hub 验签后会在确认卡展示名称、图标、版本与数据格式版本信息（已安装或存在留存数据时同时对照当前记录），确认即可部署。另外，单独安装或更新 NVR 插件时，前提是当前已装的 Hub 本身支持 NVR 原生入口。
- **显式更换发行公钥（轮换信任锚）**：仅当确认更换签名身份时，传入新目录与 `--rotate-trust-anchor`，并显式指定新公钥、指纹或 `--trust-catalog-key`。新目录通过完整校验后才轮换锚点，写入失败会回滚到旧锚点与旧目录。若回滚本身未完全成功，工具会报错 `ROLLBACK_INCOMPLETE` 并在 `details.backupPath` 给出备份路径——在重试前请先保留该备份并排查失败项（待下次安装/升级/修复彻底成功后，旧部署临时备份才会自动清理）。
- **开机或意外损坏后的修复**：用本机已保留的模板重建入口、服务和易失文件（如果连运行时文件都已丢失，直接用完整源码/安装脚本对签名目录再执行一次 `upgrade`）：
  ```sh
  sh /data/plugin/plugin-hub/current/scripts/deploy.sh repair --user-id u10001
  ```
- **撤下与卸载 Hub**：默认 `uninstall` 会移除 Hub 服务与入口配置，保留已安装插件、配置、信任锚、安全凭据及全部 `/nas/pool0` 用户数据；如需连带处理可按需附加 `--uninstall-plugins`、`--clean-security`、`--remove-trust-anchor`：
  ```sh
  sh /data/plugin/plugin-hub/current/scripts/deploy.sh uninstall --user-id u10001 --dry-run
  ```
- **彻底重装安全状态（仅在需要清空密码/会话密钥时）**：默认 `--withdraw` 保留局域网密码、会话签名密钥与 TLS 证书。若需彻底重置密码与会话签名状态，请先确认备份并停止 Hub 服务，再执行下列命令（仍会保留 TLS 证书），随后重新 `install` 并设密：
  ```sh
  cd /data/plugin/plugin-hub/current
  python3 -m hub.native_entry --withdraw --clean-security
  ```

### 4. 只读白名单诊断导出

用于排障或提交问题单，严格按字段白名单采集宿主概要、预检结果、信任锚指纹、Hub 版本与更新/自动更新状态、软件源公开元信息、近期任务摘要、受管与依赖服务状态（含 Unix Socket 权限与只读 `/healthz` 探活），并覆盖官方源及第三方源/手动安装的受管插件。快照**默认不采集日志**，绝不读取密码、Token、Cookie、私钥、软件源 PEM 公钥正文、开发者模式批准码、完整环境变量或 `/nas/pool0` 用户文件；仅在显式添加 `--include-logs`（CLI）或勾选页面选项时，采集受管服务在指定回溯窗口（`5`–`180` 分钟，默认 `60` 分钟）内的末尾日志、本次开机恢复日志，以及 `/data/plugin/plugin-hub/logs/` 下的跨重启关键日志（`persistentEntries`），并经双阶段强脱敏（无法可靠脱敏的条目直接丢弃），全局输出上限 `512 KiB`：

```sh
cd /data/plugin/plugin-hub/current
python3 -m hub.cli --user-id u10001 diagnostics --output /tmp/xmhub-diag.json
# 需要附带脱敏日志并扩大回溯窗口时：
python3 -m hub.cli --user-id u10001 diagnostics --include-logs --window-minutes 180 --output /tmp/xmhub-diag.json
```

网页端顶栏菜单中的「导出诊断信息」提供三种范围：系统概况（默认，不读取日志）、全部（附带受管服务日志）和指定插件（仅选择已安装的受管插件）。也可从插件卡片「更多操作 → 导出本插件诊断」直接选中该插件。回溯窗口可选择 15 / 60 / 180 分钟、24 小时或全部可用；日志仍受到系统重启、文件轮转和采集上限限制，不代表完整历史。查看时可以按时间、级别、来源和关键词筛选，每页最多 200 条 / 256 KiB，复制只包含当前页 JSON。下载 ZIP 会按所选导出范围及回溯窗口重新采集，不受查看筛选影响，内含同一次采集的 TXT 和 JSON。分享前请打开 ZIP 中的实际文件复核，Hub 不会自动上传。

### 5. 日志排查与级别调整

需要通过 `root SSH` 直接排查运行故障或异常重启时，可按需查看实时内存日志或跨重启持久化日志：

- **查看实时与近期 `journald` 日志**（包含常规 `INFO` 事件与完整异常调用栈，存放在内存中，重启后清空）：
  ```sh
  # 查看 Hub 或指定受管服务的最近日志与告警
  journalctl -u xiaomi-plugin-hub.service -n 100 --no-pager
  journalctl -u xiaomi-nvr.service -p warning -n 100 --no-pager
  # 查看本次开机恢复脚本输出
  journalctl -b -t xiaomi-plugin-hub-restore --no-pager
  ```
- **查看跨重启持久化关键日志**（位于 `/data/plugin/plugin-hub/logs/`，仅限 `root` 访问，保留告警、错误及关键生命周期记录，公共记录器默认单份 1 MiB、保留两份，可调整至每份 1–8 MiB；未刷新事件仍可能仅在 journal 中）：
  ```sh
  ls -la /data/plugin/plugin-hub/logs/
  tail -n 100 /data/plugin/plugin-hub/logs/hub.log
  ```
- **调整日志设置**：在 Hub 内选择日志级别（`DEBUG`、`INFO`、`WARNING`、`ERROR` 或 `CRITICAL`）和每份持久文件容量，两项均跨重启保留。新安装或更新的内置插件在服务启动时获得设置文件位置，此后调整参数无需重启；未更新的旧插件保持原行为。低于所选记录级别的事件（含持久生命周期事件）不记录；DEBUG 事件只进入内存 journal；持久文件按批次刷新，普通事件最多约等待 60 秒，重大故障及时刷写。降低容量不会立即删除旧记录，而是由后续轮转淘汰。若以往手动通过 systemd drop-in 设置过 `XMHUB_LOG_LEVEL`，该显式环境变量为有效级别时优先；第三方作者、自管独立进程和开机恢复脚本也可能有自己的日志配置。

### 手动安装第三方插件

1. **开启开发者模式**：在市场右上角打开 **自定义安装**（依次包含 **开发者模式**、**手动安装** 和 **自定义源** 三栏）。在第一栏拨动开关发起开启申请，弹窗取得凭证后开始 3 秒倒计时；阅读风险提示、勾选确认且倒计时结束后即可提交申请，弹窗内会自动滚动聚焦并高亮显示待审批栏。由于插件包可以注册系统服务并以 `root` 权限运行，请务必自行确认安装包来源可信。
2. **SSH 批准并上传安装**：通过 `root SSH` 登录 NAS，在 10 分钟有效期内执行弹窗给出的批准命令（弹窗会本地按秒倒计时，并低频静默校准与在切回页面时同步状态）。批准后刷新显示已开启（也可查看长期或临时有效期），再到 **手动安装** 栏选择 `.mihub` 文件，核对展示的名称、ID、版本、签名状态与公钥指纹后确认安装。装好后即可在第一栏关闭开发者模式——已安装的插件仍可正常打开和卸载，已启用的第三方软件源也会继续保留在线安装与更新能力。命令行可直接运行一行命令 `python3 /data/plugin/plugin-hub/current/hub/developer_mode.py <status|request|approve|revoke>`（仍兼容在 `/data/plugin/plugin-hub/current/` 下运行 `python3 -m hub.developer_mode`；`approve --code <CODE>` 可附加 `--ttl-hours <N>` 指定有效期小时数，`status` 可直接查看当前状态，其余变更命令需 `root` 执行，且均可按需指定 `--state-dir`）。[管理第三方软件源](PLUGIN_SOURCES.md)
3. **升级、降级、数据格式版本与换签规则**：
   - **在线软件源**：严格禁止任何程序版本（SemVer）降级，并校验磁盘留存数据的整数格式版本（`storedDataVersion`）是否落在新版支持的 `[minDataVersion, dataVersion]` 范围内。
   - **手动安装与保留数据校验**：Hub 会在独立元数据目录记录各插件磁盘留存数据的版本水位。在签名身份一致的前提下，如果程序版本回退但目标包与留存记录均显式声明了 `dataVersion` 且满足兼容范围，确认卡会提示「版本降级（数据格式兼容，保留配置）」，确认即可一步保留数据降级，无需先卸载；若跨 `dataVersion` 不兼容，或任一方为未声明 `dataVersion` 的旧版且设备上留有配置数据，无论直接覆盖还是先留数据卸载后再装，安装器均会拦截，并可在确认卡内勾选对应档位清理数据后再继续安装（开启开发者模式时还可额外勾选风险确认以强行保留数据安装）。未声明 `dataVersion` 的存量旧版按 `1` 参与向上升级。
   - **换签与卸载**：升级、降级或同版本重装均需按下表校验发布身份。卸载会移除该插件 ID 的安装记录与签名绑定，之后即可重装同 ID 的其他签名包或修改版（默认卸载留下的配置与数据仍受 `storedDataVersion` 保护）。若插件在默认卸载后仍有残留数据，市场卡片的 `...` 菜单会继续提供「插件信息」和「清理数据」（对于纯手动安装或源已移除的插件，列表会保留只读的「已卸载 · 保留数据」卡片，清完数据后自动消失）；也可在 SSH 执行 `python3 -m hub.cli --user-id "$OWNER_ID" clean-data <插件 ID> --clean-config` 或 `--clean-all` 清理。

| 已安装的包 | 本次上传 | 安装器行为 |
| --- | --- | --- |
| 已签名 | 同一公钥有效签名 | 允许升级或重装（第三方包需开启开发者模式） |
| 已签名 | 其他公钥或未签名 | 拒绝覆盖，提示先卸载 |
| 未签名 | 已签名 | 拒绝覆盖，提示先卸载 |
| 未签名 | 未签名 | 新旧两个版本号旁均以红字标出「未签名」并提示无法保证来自同一发布者，点击 **仍然安装** 后方可执行覆盖 |

在包结构上，`.mihub` 本质上是一个 ZIP 容器，内部的 `package.zip` 封装了插件清单、运行程序、前端界面和服务模板：市场发行包会附带 `package.sig`；第三方作者签名包则同时携带 `package.sig` 与作者 ECDSA P-256 公钥 `signer.pem`（签名覆盖 `package.zip` 的完整字节）；未签名开发包只放 `package.zip`，而带有无效签名的包会被直接拒绝。

拥有新 ID 的插件安装后会出现在已安装列表中，可以在市场里查看签名状态、版本与服务运行状况，或直接卸载。插件可通过随包配置的 Nginx 规则接入小米客户端入口，若还按 Hub 工作台代理规范接入，也可使用局域网面板卡片上的「打开插件」。

## 各插件持久化边界与升级注意

所有受管插件程序均落盘于 `/data/plugin/<plugin-dir>/releases/`，并通过 `current` 软链指向当前运行版本；默认卸载只会清理程序版本目录、专属服务单元、入口投影以及旧版本地市场目录中的安装包缓存（重装时需重新拉取或手动上传）。**插件的配置、状态与用户数据均按下表严格保留**。

| 插件 | 配置/状态及专属组件保留说明 |
| :--- | :--- |
| `devicemanager` | 持久状态位于 `/data/plugin/xiaomi-device-manager/state/`（`history.json`、`config.json`、`ups-timer.json`、`session.key`）。UPS 自动关机策略全新安装默认关闭。 |
| `dockerctl` | 持久状态位于 `/data/backup/plugins/dockerctl/state/`，Compose 编排位于 `/data/backup/plugins/dockerctl/compose/*`，受管二进制位于 `/data/plugin/dockerctl/bin/`。默认卸载保留 `state/`、`compose/` 与 `bin/`。`--clean-config` 删除 `state/`，`--clean-all` 连同删除 `compose/` 与 `bin/`。各档均保留用户的 Docker 容器、镜像、卷、网络及数据池文件。 |
| `pcbackup` | 任务定义与增量断点固定位于 `/data/backup/plugins/pcbackup/state/`，升级、回退与默认卸载全保留。 |
| `motrix` / `qbittorrent` | 任务状态位于 `/data/backup/plugins/<id>/state/`，受管下载引擎配置位于 `/data/plugin/<id>/engine-config/`。若宿主机仍运行着 `xiaomi-hub-motrix` / `xiaomi-hub-qbittorrent` 或挂着 `engine-config` 的容器，请求 `--clean-config` 清理会被安装器拦截（`409 ENGINE_CONTAINER_EXISTS`；Docker 异常无法核查时 fail-closed 返回 `409 ENGINE_CONTAINER_CHECK_FAILED`），需先在下载工作台卸载引擎容器。 |
| `nvr` | 配置、私密凭据、受管引擎配置与 SQLite 索引位于 `/data/backup/plugins/nvr/state/`，默认卸载保留；数据池录像库及导出文件在任何卸载或清理档位下均保留。**需要在重装后继续使用原录像库和时间轴，请选择默认卸载**；清除配置后将删除索引和已登记录像库记录（重装无法直接复用非空旧目录），已有原片仍可通过文件管理器或 SMB 读取。 |
| `webdav` / `115sync` / `aliyundrivesync` | 配置与任务状态位于各自持久化根目录（`/data/backup/plugins/<id>/state/` 等），卸载默认保留；重启后由开机恢复任务自动补齐 `/home/<user>/plugin/` 下的界面映射。 |
| `micloudbackup` | 账号凭据、E2EE 密钥、任务配置与 SQLite 同步账本位于 `/data/backup/plugins/micloudbackup/state/`（权限 `0700`），默认卸载保留；`--clean-config` 清除该状态目录，不删除 `/nas/pool0` 中已备份的云端数据。 |
| `songloft` | 曲库索引、歌单、小米账号授权与配置位于 `/data/backup/plugins/songloft/state/`，默认卸载保留；`--clean-config` 清除配置、账号绑定与曲库索引，数据池中的音乐原文件始终保留。 |
| 独立外部扩展插件 | 配置与状态位于 `/data/backup/plugins/<id>/state/`（`XMHUB_STATE_DIR`），持久化数据位于 `/data/backup/plugins/<id>/data/`（`XMHUB_DATA_DIR`），默认卸载均保留。`--clean-config` 仅清 `state/`；`--clean-all` 连同清除 `data/`。当 `data/` 非空时，须清理至 `--clean-all` 才会重置该插件的 `storedDataVersion` 水位。 |

### 两档受控清理契约（`hub/installer.py` / CLI / Web 弹窗）
1. **默认行为**：保留全部配置、状态与用户数据。
2. **第一档（`config` / `--clean-config`）**：需后端收到 `confirmClean=true` 且逐级校验路径无符号链接越权，清理对应插件的状态目录（`devicemanager` 清理 `/data/plugin/xiaomi-device-manager/state/`，其余插件清理各自的 `/data/backup/plugins/<id>/state/`；`qbittorrent`/`motrix` 额外清理 `engine-config/`，前提是受管容器已卸载）。对第一方插件（含 `dockerctl`）及尚无 `data/` 内容的外部插件，清完本档即重置 `storedDataVersion`。
3. **第二档（`all` / `--clean-all`，适用 `dockerctl` 及外部扩展插件）**：在第一档基础上，`dockerctl` 连带删除 `/data/backup/plugins/dockerctl/compose` 与 `/data/plugin/dockerctl/bin`；外部扩展插件连带删除 `/data/backup/plugins/<id>/data`。清理第一档后若仍有本档残留目录，可通过已卸载卡片 `...` 菜单的「清理数据」或 `clean-data --clean-all` 二次进入清理。
4. **永久红线**：无论选择哪一档，**永不删除 `/nas/pool0` 数据池文件、Docker 现有业务容器/镜像/卷/网络及小米原厂组件**。

## 失败回退原则

一旦某次插件安装、升级或代理部署中断失败：立即停止变更，恢复本批自有的程序软链、systemd unit 与专属 `/etc/nginx/conf.d/luci/*.conf`，并经 `nginx -t` 确认无误后再重载；注册表只还原受影响键名，避免覆盖同期其他官方应用的变动；绝不以排查或回退为由清空数据池文件或用户容器。
