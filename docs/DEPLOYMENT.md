# 部署、升级与回退指南

本文说明发行目录的打包校验、NAS 上的一键部署/升级/修复/卸载命令，以及出错回退与数据保留规则。本文档仅作技术操作参考，**在真实 NAS 上执行任何变更或清理前必须得到机主明确授权**（详见 [`AGENTS.md`](../AGENTS.md)）。

> 各固件的安装、重启及 OTA 验收范围见[验证基线](VALIDATION.md)。

## 打包与离线构建目录

自建目录时，在装有 Python 3.12 或更高版本与 OpenSSL 的开发机上执行以下命令。签名私钥应保存在仓库、输出目录和 NAS 之外，可用各脚本的 `--help` 查看全部参数。

```powershell
# 1. 构建机需安装 Pillow 校验图标尺寸与格式
python -m pip install Pillow

# 2. 构建含 NVR 的目录前，准备 Git 与 Go 1.26.2（或用 --mibee-nvr-bin 传入已校验的补丁构建）
# NVR_GO_BINARY 可指定 Go 可执行文件；否则使用 PATH 中的 go
# 从仓内适配器打包并签名，下载官方 rclone，并从固定源码和补丁构建 NVR ARM64 引擎
python -X utf8 scripts/build_catalog.py --output artifacts/catalog

# 3. 校验完整性、分离签名、SHA256SUMS.txt 与隐私边界，生成 verification.json
python -X utf8 scripts/verify_release.py --catalog-dir artifacts/catalog
```

- **构建密钥**：优先使用 `--signing-key <path>`，其次使用环境变量 `XMHUB_SIGNING_KEY`。指定的文件必须已存在，除非同时加 `--create-key`。两者均省略时，首次构建会在 `~/.config/xiaomi-nas-plugin-hub/signing-key.pem` 创建 P-256 开发私钥，后续构建沿用该密钥。私钥须位于仓库和输出目录之外。构建结果会显示所用私钥路径及公钥的 DER SHA-256 指纹。
- **离线构建与测试**：如果构建机无法联网拉取 `rclone`，正式构建可通过 `--rclone-bin <path>` 传入预先核对过 SHA-256 的 Linux ARM64 `rclone` 可执行文件；若仅用于离线测试或 CI，可加 `--allow-missing-rclone` 跳过该文件（产出的 WebDAV 包仅供测试，不能作正式分发）。
- **随包 `rclone` 分发合规要求**：正式发布含 `rclone` 的 WebDAV 包时，二进制内置在插件的 `bin/rclone`，许可与源码声明文件随包置于插件 `licenses/` 目录下，发布方须在下载页旁一并提供 [`RCLONE-NOTICE.txt`](../adapters/webdav/licenses/RCLONE-NOTICE.txt)、[`RCLONE-DEPENDENCIES.txt`](../adapters/webdav/licenses/RCLONE-DEPENDENCIES.txt) 与 [`RCLONE-SOURCE-NOTICES.txt`](../adapters/webdav/licenses/RCLONE-SOURCE-NOTICES.txt)，确保持续提供对应源码及镜像下载途径。

NVR 默认使用 [`scripts/build_nvr_engine.py`](../scripts/build_nvr_engine.py) 从固定官方源码与仓内补丁构建 `v0.15.0-hub.9`，要求精确 Go 1.26.2；编译结果必须匹配发行清单中的 SHA-256，也可复用已核对摘要的构建缓存。完整命令和源码范围见[引擎重建说明](../adapters/nvr/patches/README.md)。使用预先构建的 Linux ARM64 成品时传入 `--mibee-nvr-bin <path>`，仍会校验同一摘要；未修改的官方发行二进制不满足当前 pin。

[运动检测离线评测工具](../scripts/nvr-motion-eval/README.md)供开发者在 Windows 或 Linux 上按需运行。市场构建和部署只打包正式 Go 检测器，ViBe、评测程序及其编译工具均留在开发机。

包内包含引擎构建能力记录、源补丁、重建脚本和[引擎声明](../adapters/nvr/licenses/MIBEE-NVR-NOTICE.txt)，正式验签同时检查对应关系。引擎运行管理 API 与录制进程，工作台使用插件自带前端；管理器为标记的源码构建显式设置 `NVR_ALLOW_EMPTY_UI=1`，不依赖上游 Web UI。离线契约测试可在构建与验签时传入 `--allow-missing-mibee-nvr`，现有 CI 的离线目录验证继续使用该选项；其产物不构成完整 NVR 发行包。

## 正式安装包的分发与核对

正式版从[项目 GitHub Releases](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases) 按版本分发。从 [v1.1.0](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/tag/v1.1.0) 起，Hub 安装包、插件目录和 Windows 伴侣统一使用项目的长期 P-256 发行密钥签名。正式安装指南固定项目发行公钥的 DER SHA-256 指纹。首次安装信任提供该指南的正式渠道。需要额外核验时，机主可通过独立渠道与维护者核对指纹。

**首次安装者**请按[首次安装指南](INSTALL.md#1-下载并核对签名)从同一 Hub Release 下载安装包及其签名，从指南的固定入口获取长期发行公钥。用 OpenSSL 核对公钥 DER 指纹和整包签名后执行预检，已核对的公钥可留作以后使用。指南中的命令可直接在 NAS 的 root SSH 终端运行。若在可信电脑上先完成验签和解包，将解出的完整 `xmhub-deploy` 目录传到 NAS，再从指南第 2 步继续。

Hub 安装包的外层签名覆盖安装器、Hub 运行时和市场索引。NAS 上的索引包括签名清单和图标。业务插件按需下载，首次安装使用包内固定的发行公钥指纹，已有安装继续使用设备上固定的公钥。

订阅、停用和自建软件源见[插件软件源](PLUGIN_SOURCES.md)。

### 维护者发布 Hub 或单个插件

已有联合 Release 的签名附件仍可通过原标签下载。独立发布后，市场按在线清单中每项记录的标签获取插件。

准备 Hub `1.3.2` 时，先发布 `pcbackup`，从公开签名清单核对 `pcbackup` 条目为 `1.7.1-hub.9` 且对应的 `.mihub` 可下载，再发布 `hub`。这样 Hub 安装包内的清单也包含新的 PC 备份版本。发行流程会在 Hub Release 中附上同一源码提交的[本版升级说明](releases/v1.3.2.md)。

在 GitHub 的 **Actions → Release → Run workflow** 选择 `main`，用 `target` 选择 `hub`、一个插件 ID 或 `windows-companion`。默认演练会用临时密钥构建并校验所选目标，签名产物可从该次运行下载。正式发布时勾选 `publish`，受保护的 `release` 环境提供 `XMHUB_RELEASE_SIGNING_KEY`，工作流公开附件后会匿名回读。Windows 伴侣使用 `companion-v<版本>` 标签，发布便携 ZIP、更新清单及各自的分离签名，共四项附件。GitHub 的 Latest 继续指向 Hub。[Actions 发版工作流](../.github/workflows/release.yml)

在本地签名机上发布 Hub 或插件时，使用 Git 和已登录的 GitHub CLI。维护者需要能够推送标签和清单候选分支、上传草稿附件以及触发 Actions。构建环境见上文。将 `XMHUB_SIGNING_KEY` 设为仓库外的正式 P-256 私钥路径，或在命令末尾传入 `--signing-key <路径>`。默认分支上的工作流使用仓库内固定的发行公钥验签。

```powershell
# 发布 hub/VERSION 中的稳定版
python -X utf8 scripts/publish_release.py hub

# 只发布 NVR，版本取自 adapters/nvr/spec.json
python -X utf8 scripts/publish_release.py plugin nvr
```

两条命令默认构建当前 `HEAD` 的已提交内容，也可用 `--ref <提交>` 指定发行源码。脚本从源码生成标签，上传签名草稿并跟踪对应的 Actions 运行。中断后可以对同一提交重跑。已公开的附件按原始内容复用，修订已发版本应提升版本号。

- **Hub** 使用 `vX.Y.Z` 标签。手动安装下载 `xmhub-bootstrap.tar.gz` 和 `xmhub-bootstrap.tar.gz.sig`。更新器使用 `hub-release.json` 和分离签名读取版本、精确标签、安装包文件名、字节数和 SHA-256。发布流程验签并匿名核对公开附件后，将这两个清单文件一起更新到 `hub-stable` 分支。GitHub 继续把 Hub 标为 **Latest**，供 v1.1.0 等旧更新器发现首次升级。安装包带入已签名的市场清单和图标。若尚无 `catalog` 分支，安装包使用已签名的空清单，首个插件发布后即可在线获取。包含开发工具的版本还提供同标签的 SDK、元数据及其签名。[SDK 下载与验签](EXTENSION_DEVELOPMENT.md#获取-sdk)
- **插件** 使用 `plugin-<id>-v<version>` 标签，每个 Release 只提供该插件的已签名 `.mihub`。插件保留自己的稳定或预发行状态，Latest 留给 Hub。Actions 验签并确认附件可匿名下载后，才将该插件的清单条目与图标更新至 `catalog` 分支。NAS 从 [raw 插件清单](https://raw.githubusercontent.com/zhao0349/xiaomi-nas-plugin-hub/catalog/catalog.json) 获取版本和下载位置。
- **并行发布**时，Actions 只接受基于当前清单的更新。如果另一款插件先发布，本地命令会读取最新清单、合入自己的条目并重新签名。请让命令运行至结束，或在签名机上用同一命令续跑。[发布工作流](../.github/workflows/publish-catalog.yml)

GitHub Release 页面提供每个上传附件的 SHA-256，并为发行标签生成项目源码归档。镜像用户可通过发行说明里的 GitHub 源码链接取得同一版本的前端、插件、Windows 伴侣源码、锁文件、构建脚本和本地补丁。各组件的固定上游源码、重建和重链接材料见组件说明，发布前须从接收者身份核实链接和下载权限。[授权范围](../COPYING.md) · [组件再分发说明](UPSTREAMS.md)

启用签名更新清单时，若最新公开 Hub 是使用旧流程发布的版本，可在 **Actions → Seed Hub stable manifest** 选择 `main` 并填写该版本的精确标签（如 `v1.1.0`）。工作流验证已公开安装包和原签名，为该包签发清单并写入 `hub-stable`。原 Release 的附件、标签和发布时间保持不变。之后发布 Hub 时，正常发行流程会维护该分支。

### 同步发行产物到 Gitee

GitHub 正式发布成功后，[发行镜像工作流](../.github/workflows/mirror-gitee.yml)会把已公开的 Release 附件按原名同步到 [Gitee 下载页](https://gitee.com/zhao0349/xiaomi-nas-plugin-hub/releases)，包括预发行插件。它保留原签名，上传后匿名读回附件，比对 GitHub 公布的大小和 SHA-256，再同步签名 `catalog` 分支。Gitee 首页、许可证和第三方声明随同步更新，源码、问题反馈和贡献入口指向 GitHub。项目的签名密钥仅用于原发行流程。

维护者在 GitHub 的 `gitee-mirror` 环境配置密钥 `GITEE_MIRROR_TOKEN`，值为可写入目标 Gitee 仓库的 `projects` 私人令牌，并将环境部署分支限制为 `main`。令牌到期后在该环境更换。发布演练会跳过镜像。镜像传输失败时，可在 **Actions → Mirror releases to Gitee → Run workflow** 选择 `main` 重试，填写标签可补单个发行版，留空可补齐所有已公开发行版。同名附件内容冲突会保留现场并报告失败。

镜像确认 Gitee 对应标签的安装包可用后，原样同步 `hub-stable` 中的清单和签名，并在镜像首页提供该标签的下载入口。新版 Hub 会自动尝试这个镜像。插件仍按各自绑定源的签名清单判断更新，内置第一方源只需保留一份。两个平台在下载页显示的 **Latest** 徽标均不参与新版客户端的版本判断。

## 部署前检查

1. 确认操作范围已获机主授权，核对设备型号、固件版本、架构（RP05 为 ARM64/`aarch64`）、SSH、`docker` 与 `/data` 剩余空间。
2. 只读盘点当前已安装插件、占用端口、Nginx 与 systemd 配置及已有恢复脚本；在本地或私有位置留存配置备份，切勿放入 Git 仓库。
3. 正式包按[分发与核对步骤](#正式安装包的分发与核对)验签后再执行安装器。自建时，将同一版本的 `hub/`、`scripts/deploy.sh`、`adapters/hub-store/`、`adapters/hub-restore/` 和已验签的 `catalog/` 按原目录结构传到 NAS 的部署目录。

## 一键部署、日常维护与卸载

日常运维直接调用极薄的 POSIX Shell 包装脚本 [`scripts/deploy.sh`](../scripts/deploy.sh)（内部转发至 [`hub/deploy.py`](../hub/deploy.py)），支持 `--json` 结构化输出，传入非 `/` 的 `--root <dir>` 时会自动禁用宿主机 `systemctl`/`nginx` 方便隔离演练；执行过程受 `/run/lock/xiaomi-plugin-hub-deploy.lock` 排他保护（并发碰撞返回退出码 `2`）。

### 1. 只读预检（不写入设备）
```sh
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

# 正式 Release 已内置官方公钥指纹时，使用该版本的安装器与签名目录
sh scripts/deploy.sh install --user-id "$OWNER_ID" --catalog "$CATALOG"
```

- **局域网管理密码设置**：在交互式 root SSH 终端正式安装时，脚本会隐藏提示输入两次至少 12 个字符的局域网管理密码；自动化无交互安装可通过 `--lan-password-stdin` 从标准输入传入单行密码（`--dry-run` 会跳过此步骤）。如果设备上已有有效密码，后续重复安装、升级或修复都会保留原密码不变。
- 若已有信任锚，仍用**旧 `admin-token`** 登录且尚未设置局域网密码，请从新版部署目录运行 `sh scripts/deploy.sh install --user-id "$OWNER_ID" --catalog "$CATALOG"`。安装器复用已固定的公钥，提示机主设密，成功后移除旧令牌。已有管理密码的设备可按下节流程升级。
- **登录、改密与异常重设**：安装后用同局域网浏览器访问 `https://<NAS-IP>:18443`，输入机主账号 ID 和密码登录；如需修改密码，可在已登录页面右上角菜单点「重置密码」（新写入的记录带校验和，保存后其余局域网会话自动失效）。万一密码文件损坏或缺失，首页会直接展示相同的设密表单，首位通过该表单成功设密的局域网访问者将取得机主访问权（若存储暂时只读不可写，系统会报错并保护既有文件不被覆盖）。

### 3. 升级、修复、换钥与受控卸载

- **日常升级**（保留所有已安装插件、配置、状态、原生投影与既有信任锚）：
  从市场右上角菜单打开「关于」，点击「检查更新」。NAS 首先到 GitHub 读取 Hub 稳定版清单及签名，必要时再尝试 Gitee。设备用本机固定的发行公钥验签，清单版本高于本机时显示「一键安装」。安装前再次确认清单版本，按精确标签下载并核对大小、SHA-256、安装包签名和包内版本。服务重启后可在「关于」查看结果。两个站点都找不到清单时会提示暂无稳定版清单；联网或验签失败会提示重试。

  旧版市场首次获得此入口，或需要离线升级时，上传已核验的新版部署文件（`hub/`、`adapters/hub-store/`、`adapters/hub-restore/`、`scripts/deploy.sh`）与同版 `catalog/`，**从新版目录执行**：
  ```sh
  cd /tmp/xmhub-deploy-new
  sh scripts/deploy.sh upgrade --user-id u10001 --catalog /tmp/xmhub-deploy-new/catalog
  ```
  已有信任锚的设备会沿用本机公钥验签，即使新版安装器内置了另一枚官方指纹也可继续升级。同一自建目录重复 `install --trust-catalog-key` 会复用匹配的锚点，公钥变更则返回 `TRUST_ANCHOR_MISMATCH`。旧版安装若缺少信任锚，`upgrade` 会返回 `TRUST_ANCHOR_MISSING`，请按上面的首次安装步骤固定公钥（若是从废弃风控版跨越升级，建议先按下方「洁净重装边界」处理）。
  Hub 升级保留已装插件运行版本。市场从本仓库 `catalog` 分支的 `catalog.json` 查询插件版本。点击卡片的安装或更新按钮后，Hub 从公开 Release 下载、验签并安装。下载期间可点取消并确认，进入安装阶段后须等待结果。命令行可从 Hub 的 `current/` 执行 `python3 -m hub.cli --user-id "$OWNER_ID" install <插件ID>`，随后核对运行版本和服务状态。

  无法从 NAS 访问 Release 时，可在另一台设备下载该插件的 `.mihub`，在市场右上角的「自定义安装 → 手动安装」中上传。第一方签名包在开发者模式关闭时也可安装。Hub 验签后显示名称、图标和版本，已安装时同时显示当前版本。确认后开始安装。如需装回旧版，须先卸载当前版本。
  单独更新 NVR 的前提是既有 Hub 支持 NVR 原生入口。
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

用于排障或提交问题单，严格按字段白名单采集宿主摘要、预检结果、信任锚指纹及受管插件状态，**默认不采集日志**，也绝不读取密码、Token、Cookie、私钥、完整环境变量或 `/nas/pool0` 用户文件；仅在显式加 `--include-logs`（CLI）或勾选页面选项时抓取受管 unit 最近 60 分钟警告/错误日志并经双阶段脱敏（无法可靠脱敏的条目直接丢弃），全局输出上限 `512 KiB`：

```sh
cd /data/plugin/plugin-hub/current
python3 -m hub.cli --user-id u10001 diagnostics --output /tmp/xmhub-diag.json
```

也可直接在网页端顶栏点击「诊断导出」，弹窗先展示纯文本完整快照，确认无敏感内容后再下载（预览与下载完全同字节，工具不会主动上传任何数据）。

### 手动安装第三方插件

1. 在市场右上角打开 **自定义安装**。第一栏是 **开发者模式**，下面依次是 **手动安装** 和 **自定义源**。在第一栏申请开启开发者模式，阅读风险提示，勾选确认，等待 3 秒后提交申请。插件包可以安装系统服务并以 root 权限运行，请自行核对来源。
2. 用 root SSH 登录这台 NAS，执行弹窗为本次申请生成的批准命令。批准码有效期为 10 分钟。页面显示已开启后，在 **手动安装** 栏选择 `.mihub` 文件，核对名称、ID、版本、签名状态和公钥指纹，再确认安装。安装完成后可在第一栏关闭开发者模式。已装插件可继续运行和卸载，已启用的第三方源仍可安装及更新插件。[管理第三方软件源](PLUGIN_SOURCES.md)
3. 升级和同版本重装均按下表处理。覆盖时还须满足目标版本不低于已安装版本。卸载会移除该 ID 的安装和签名记录，随后可按首次安装规则安装同 ID 修改版。默认卸载保留的配置与数据可能由修改版继续使用。

| 已安装的包 | 本次上传 | 安装器行为 |
| --- | --- | --- |
| 已签名 | 同一公钥有效签名 | 允许升级或重装。第三方包需要开发者模式 |
| 已签名 | 其他公钥或未签名 | 提示先卸载 |
| 未签名 | 已签名 | 提示先卸载 |
| 未签名 | 未签名 | 两个版本号旁均用红字标注「未签名」，提示无法保证来自同一发布者。点击 **仍然安装** 后覆盖 |

`.mihub` 是 ZIP 容器，插件清单、程序、界面和服务模板保存在其中的 `package.zip`。市场包附带 `package.sig`。第三方签名包在外层同时放入 `package.sig` 和作者的 P-256 公钥 `signer.pem`，签名覆盖 `package.zip` 的完整字节。未签名包的外层只放 `package.zip`。带有无效签名的包会被拒绝。

新 ID 的插件会出现在已安装列表，可在市场查看签名、版本和服务状态，或执行卸载。插件可通过包内 Nginx 配置提供客户端入口；局域网面板的「打开插件」适用于已接入 Hub 工作台代理的插件。

## 各插件持久化边界与升级注意

所有受管程序落盘于 `/data/plugin/<plugin-dir>/releases/`，由 `current` 链接指向运行版本。默认卸载移除程序版本、专属服务、入口和旧版市场目录中该插件的安装包。重装会重新下载，也可手动上传。**插件配置、状态和用户文件按下表保留**。

| 插件 | 配置/状态及专属组件保留说明 |
| :--- | :--- |
| `devicemanager` | 持久状态位于 `/data/plugin/xiaomi-device-manager/state/`（`history.json`、`config.json`、`ups-timer.json`、`session.key`）。UPS 自动关机策略全新安装默认关闭。 |
| `dockerctl` | 持久状态位于 `/data/backup/plugins/dockerctl/state/`，Compose 编排位于 `/data/backup/plugins/dockerctl/compose/*`，受管二进制位于 `/data/plugin/dockerctl/bin/`。默认卸载保留 `state/`、`compose/` 与 `bin/`。`--clean-config` 删除 `state/`，`--clean-all` 连同删除 `compose/` 与 `bin/`。各档均保留用户的 Docker 容器、镜像、卷、网络及数据池文件。 |
| `pcbackup` | 任务定义与增量断点固定位于 `/data/backup/plugins/pcbackup/state/`，升级、回退与默认卸载全保留。 |
| `motrix` / `qbittorrent` | 任务状态位于 `/data/backup/plugins/<id>/state/`，受管下载引擎配置位于 `/data/plugin/<id>/engine-config/`。从旧文件属主版本升级时，建议先等运行中任务完成，升级插件后在各自下载工作台点一次**「重新部署受管容器」**，之后新建的下载文件与目录才会采用机主 UID/GID（历史文件保持原属主）。若宿主机仍运行着 `xiaomi-hub-motrix` / `xiaomi-hub-qbittorrent` 或挂着 `engine-config` 的容器，请求 `--clean-config` 清理会被安装器拦截（`409 ENGINE_CONTAINER_EXISTS`；Docker 异常无法核查时 fail-closed 返回 `409 ENGINE_CONTAINER_CHECK_FAILED`），需先在下载工作台卸载引擎容器。 |
| `webdav` / `115sync` / `aliyundrivesync` | 配置与任务状态位于各自持久化根目录（`/data/backup/plugins/<id>/state/` 等），卸载默认保留；重启后由开机恢复任务自动补齐 `/home/<user>/plugin/` 下的界面映射。 |

### 两档受控清理契约（`hub/installer.py` / CLI / Web 弹窗）
1. **默认行为**：保留全部配置、状态与用户数据。
2. **第一档（`config` / `--clean-config`）**：需后端收到 `confirmClean=true` 且逐级校验路径无符号链接越权，清理插件自身状态目录（`devicemanager` 清理其私有 `state/`；`qbittorrent`/`motrix` 额外清理 `engine-config/`，前提是受管容器已卸载）。
3. **第二档（`all` / `--clean-all`，仅 `dockerctl`）**：在第一档基础上连带删除 `/data/backup/plugins/dockerctl/compose` 与 `/data/plugin/dockerctl/bin`。
4. **永久红线**：无论选择哪一档，**永不删除 `/nas/pool0` 数据池文件、Docker 现有业务容器/镜像/卷/网络及小米原厂组件**。

## 失败回退原则

一旦某次插件安装、升级或代理部署中断失败：立即停止变更，恢复本批自有的程序软链、systemd unit 与专属 `/etc/nginx/conf.d/luci/*.conf`，并经 `nginx -t` 确认无误后再重载；注册表只还原受影响键名，避免覆盖同期其他官方应用的变动；绝不以排查或回退为由清空数据池文件或用户容器。
