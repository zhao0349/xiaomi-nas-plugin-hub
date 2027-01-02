# 独立插件开发与发布

从 Hub `1.3.2` 起，市场支持根据第三方插件包内的描述自动注册市场条目、原生固定入口与本地服务；作者在自己的独立仓库维护和发版，机主核对并信任其软件源公钥后，Hub 就会用这枚公钥统一校验清单和安装包。由于插件最终作为 NAS 本地服务运行，部署前请务必核实来源、签名身份与具体用途。

## 创建、预览和首次安装

在开发机准备好 Python 3.11+，按[获取 SDK](#获取-sdk) 的说明把开发工具保存为工作目录下的 `xmhub-plugin.pyz`。下载发行版 SDK 时需要 OpenSSL 验签，从源码打包 SDK、预览模板和生成未签名开发包只需 Python 标准库。下面命令适用于 Windows PowerShell、Linux 与 macOS，若系统只提供 `python3` 命令，请用它替换示例中的 `python`。

1. **初始化模板并本地检查**：下面的示例创建一个带后端查询接口的 Python 插件项目，实际使用时请将作者名、源码仓库地址、插件 ID、固件数字 ID 与端口替换成自己的值；如果是纯静态网页插件，把 `--template wsgi` 换成 `--template static` 即可。

   ```sh
   python ./xmhub-plugin.pyz init ./garden-search --template wsgi --id garden-search --plugin-id 59013 --port 19883 --author Developer --source https://github.com/example/garden-search
   python ./xmhub-plugin.pyz check ./garden-search
   python ./xmhub-plugin.pyz dev ./garden-search --port 8000
   ```

2. **预览插件并生成开发包**：在浏览器打开 `http://127.0.0.1:8000/`，输入 `PNG` 并点「查询」，界面应只显示「PNG · 图片」这一条（`static` 模板直接在浏览器端过滤，`wsgi` 模板则会把 `keyword=PNG` 交给 `backend/app.py` 处理）。按 `Ctrl+C` 停止预览后，即可先生成一个未签名开发包供本机试装：

   ```sh
   python ./xmhub-plugin.pyz pack ./garden-search --unsigned --out ./garden-search/dist
   ```

3. **上传到 NAS 试装**：在开启了开发者模式的 NAS 上打开市场右上角的「自定义安装 → 手动安装」，上传刚才生成的 `.mihub` 包；认真核对页面显示的插件名称、版本、签名状态和安装影响后确认安装，完成后直接从市场卡片点开插件验证效果。
4. **准备对外发布独立源**。将插件代码推送到 `--source` 所指仓库，按[签名并运行独立软件源](#签名并运行独立软件源)生成并备份本软件源的长期签名密钥。SDK 1.6.1 可手动发布。等 SDK 1.6.2 正式发布并确认标签和附件可用后，单插件仓库也可使用[自动发布流程](#从-github-actions-发布单个插件)。机主端只需开启开发者模式、在「自定义安装 → 自定义源」填入清单 URL 并核对公钥指纹，即可直接订阅和安装；若设备上此前曾用同一 ID 手动装过未签名开发包，须先执行一次默认卸载以清除未签名身份，再从新软件源安装。

如果想直接参考完整真实项目，也可以从[录像容量计算器](https://github.com/zhao0349/xmhub-storage-calculator)或[NAS 便笺](https://github.com/zhao0349/xmhub-quicknote)复制代码模板，修改 `plugin.json` 中的身份标识、版本号和注册资源后，直接从第 1 步的 `check` 开始。

## 获取 SDK

- **正式下载**。将[下载脚本](../scripts/download_plugin_sdk.py)保存到开发目录，命名为 `download_plugin_sdk.py`。SDK 独立使用 `sdk-vX.Y.Z` 标签，每个 Release 只提供 `xmhub-plugin-<version>.pyz` 和对应的 `.pyz.sig`。下载脚本也兼容随 Hub `v1.3.2` 至 `v1.6.0` 发布的三文件格式。

  现在即可使用已发布的 [SDK 1.6.1](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/tag/sdk-v1.6.1)。该版的 `init` 不生成发布工作流，标签中也没有可复用工作流。请继续使用下文的手动签名和清单发布步骤。

  ```sh
  python download_plugin_sdk.py 1.6.1 --output xmhub-plugin.pyz
  ```

  等 `sdk-v1.6.2` 正式发布后，确认该标签下存在 `.github/workflows/publish-extension.yml`，再下载并验签新版本。以下三种查询方式应各自只输出 `1.6.2`，旧版没有这些命令。

  ```sh
  python download_plugin_sdk.py 1.6.2 --output xmhub-plugin.pyz
  python xmhub-plugin.pyz --version
  python xmhub-plugin.pyz -V
  python xmhub-plugin.pyz version
  ```

  单独下载和验签也可以使用 Python 3.10。下载脚本优先使用 `PATH` 中的 `openssl`。找不到时，Windows 会检查默认安装目录下的 Git for Windows（含 UCRT64）和 OpenSSL-Win64。macOS 会优先查找 Apple Silicon 和 Intel 版 Homebrew 的 OpenSSL 3。

  Linux 和 macOS 上自动查找的备用程序必须是可执行的普通文件，归当前用户或 root 所有，且组和其他用户均无写权限。脚本使用符号链接的最终目标，在读取公钥和验证签名前分别复查。若下载期间程序被替换或权限不再符合要求，脚本会停止并保留已有 SDK。请核实安装位置和权限后重试。

  若 Homebrew 的 OpenSSL 归另一位管理员所有，自动查找会跳过它。若系统自带的 LibreSSL 不支持所需命令，或需要通过特定符号链接启动程序，请先确认程序来源可信，再把对应入口所在的目录（如 Homebrew 的 `openssl@3/bin`）放在 `PATH` 最前面。

  下载脚本从固定地址取得项目发行公钥，核对指纹后按附件格式验签。独立发行版用 `.pyz.sig` 验证 `.pyz`，再检查内置版本号与最低 Hub 版本声明。旧版用 `.json.sig` 验证 `.json` 清单，再按已签名的清单核对 `.pyz` 的文件名、版本与 SHA-256。全部校验通过后才写入目标文件。

  首次信任取决于你获取下载脚本的渠道。手工核验时，请从同一 Release 取得对应格式的所有附件，按[发行公钥下载与指纹核对](INSTALL.md#离线安装与手工核验签名)取得 `repository-public.pem` 并确认指纹，用 `openssl dgst -sha256 -verify` 验证相应文件。旧版还需用 `openssl dgst -sha256` 计算 `.pyz` 摘要，与清单中的 `sha256` 比对。

- **从源码构建**：不方便使用发行附件时，也可以克隆本仓库并检出到对应提交（建议使用完整 SHA 固定版本），再用仓库脚本直接打包生成工具，这一步无需任何维护者签名密钥。普通源码构建的 `init` 保留手动发布方式，不会为尚未发布的版本生成 GitHub Actions 调用文件。

  ```sh
  git clone https://github.com/zhao0349/xiaomi-nas-plugin-hub.git hub-sdk-source
  python ./hub-sdk-source/scripts/build_plugin_sdk.py --output ./xmhub-plugin.pyz
  ```

## 项目布局

每个独立插件的根目录结构保持简洁一致：

| 路径 | 用途说明 |
| --- | --- |
| `plugin.json` | 声明插件身份、版本号、兼容范围以及待注册的服务与入口资源（具体字段见下表） |
| `ui/index.html` | 插件主界面入口；页面引用的样式、脚本与后端 API 请求均应使用相对 URL |
| `backend/app.py` | 可选后端入口；导出标准 WSGI `application(environ, start_response)` 函数以承接 `/api/…` 路径请求 |
| `.github/workflows/release.yml` | SDK 1.6.2 起的正式发行包可生成的单插件发布工作流，手动发布时无需此文件 |
| `icon.png` | 插件图标，须为正方形 PNG 图片，文件体积不超过 2 MiB |
| `LICENSE` | 插件自身的许可协议文本，随包分发；SDK 模板内置代码与图标默认采用 `GPL-3.0-only`，当你将其完全替换为自己的代码与素材后，可按实际选用的协议同步更新本文件及 `plugin.json` 中的 `license` 字段 |

`plugin.json` 的关键字段规范如下：

| 字段 | 规范要求 |
| --- | --- |
| `id`、`name`、`summary` | `id` 需保持全局稳定，长度为 3–40 个小写字母、数字或连字符，且须以字母或数字开头；不可使用 Hub 保留标识（`pluginhub`、`plugin-hub`、`communitystore`、`www`）或内置第一方插件标识（`devicemanager`、`dockerctl`、`pcbackup`、`motrix`、`webdav`、`qbittorrent`、`115sync`、`aliyundrivesync`、`nvr`）；显示名称 `name` 最长 40 个字符 |
| `version`、`minHubVersion` | 插件自身版本号与所需的最低 Hub 版本；本套外部扩展契约自 Hub `1.3.2` 起生效（若声明 `dataVersion` 则 `minHubVersion` 须不低于 `1.3.4`） |
| `dataVersion`、`minDataVersion` | 可选整数（`>= 1`），用于声明插件读写与迁移的数据格式版本区间（`1 <= minDataVersion <= dataVersion`，省略 `minDataVersion` 时默认为 `1`）。省略两字段时打包清单不写入对应键，以兼容 Hub `1.3.2`–`1.3.3`；声明后 Hub 会在同 `dataVersion` 区间内允许手动一步降级并继续沿用数据，跨版本不兼容时则默认拦截 |
| `autoUpdate`、`suppressUpdate` | 可选布尔值。`autoUpdate` 默认为 `true`，设为 `false` 时禁止该版本通过自动更新升级，仅允许机主手动更新；`suppressUpdate` 默认为 `false`，设为 `true` 时完全停止通过市场清单推送安装或更新该版本（仍可在 GitHub Release 手动下载 `.mihub` 离线安装） |
| `architecture` | 纯网页插件或仅依赖标准库 Python 的插件填 `any`；若随包携带 RP05 原生编译二进制，则填 `linux-arm64` |
| `author`、`source`、`license` | 作者名称、公开 HTTPS 源码仓库页面及标准许可证标识（如 `GPL-3.0-only`） |
| `category` | 归属分类，可选 `monitoring`、`container`、`backup`、`download`、`files` 或 `media` |
| `pluginId`、`port` | 固件注册用的正整数应用 ID 与 `1024–65535` 范围内的端口号；其中 `pluginId` 不可使用 Hub 与内置保留号段（`11002`、`11101–11109` 及自定义 Web 卡片保留号段 `12001–12999`），`port` 不可使用 Hub 保留端口（`18119`、`18443`）；SDK 会在初始化、校验与打包阶段拦截上述保留值，若与设备上已安装插件冲突，安装器也会明确报错拦截（实际业务通信统一走独立 Unix socket） |

## 运行、调试与升级

SDK 默认打包生成 `entry.type = unix-http` 的 `bundle-v1` 格式插件包。安装器负责托管程序目录 `/data/plugin/<id>/current`、systemd 服务单元、Nginx 反向代理、入口图标及固件注册投影；适配器会自动监听专属路径 `/run/xmhub-<id>/http.sock`，将已经过 Hub 认证的请求（含 `GET` 与 `POST`）转发给插件后端，并通过 `GET /healthz` 返回存活状态、最近一次已认证用户活跃时间戳 `lastUserActivityAt`，以及是否需要推迟重启更新的 `deferUpdate`（及可选 `deferReason`）。带有后端的插件如需在特定任务执行期间阻止自动更新重启服务，可在 `backend/app.py` 中额外导出无参函数 `defer_update()`，返回布尔值或 `(defer: bool, reason: str)` 元组。后端代码可直接读取 WSGI 环境变量 `environ["REMOTE_USER"]` 获取当前已认证的机主 ID，也能正常读取随包打包的资源文件；但若后端用到额外解释器、二进制程序或第三方库，作者必须确保其兼容目标 NAS 固件环境并将依赖随包附上。

受管 SDK 服务停止（例如升级、重启或 UPS 触发系统关机）时，运行时收到 SIGTERM/SIGINT 后不再接收新 HTTP 请求，等待已接受的请求返回，再正常退出 Python。后端可在 `backend/app.py` 导出两个可选的无参函数：`begin_shutdown()` 在停止受理请求后、等待在途请求之前调用，只用于发出停止或取消信号（不要等待线程或关闭仍在使用的资源）；`shutdown()` 在请求排空后、Python 退出前调用，用于保存已有断点并关闭资源，未能完整收尾可返回 `False`。两个函数均须幂等、尽量短时，不要覆盖 SDK 的停机信号处理。现有 `atexit.register(close)` 用法仍兼容，但对于需要显式取消的线程池等后台任务，应优先使用 `shutdown()`，避免 Python 在执行 atexit 前等待线程结束。新生成的 systemd 单元停机总上限为 30 秒，若正在处理的请求无法及时结束，可能连同退出函数一起被强制终止；突然断电也不会执行退出函数。插件的子进程可能同时收到 systemd 的停机信号，作者需自行处理子进程的正常退出。因此重要状态仍应在运行过程中原子持久化，并在启动时对账或恢复。既有插件包不需要迁移数据，但只有重新使用新版 SDK 打包安装后才具有此退出行为。

需要注意，小米 Windows 客户端内的微应用资源有时会通过客户端本地 HTTPS 代理访问。因此需要请求后端接口的前端页面，应在 HTML `<head>` 中加入 `<meta name="plugin-base-path" content="__COMMUNITY_BASE_PATH__">`，交由 Hub 在渲染时注入真实入口前缀；构造接口请求地址时，Windows 微应用环境应相对于宿主提供的 HTTP(S) `window.__MICRO_APP_PUBLIC_PATH__` 解析，普通浏览器则可直接基于 `document.baseURI` 解析，并在调用 `fetch` 时统一携带 `credentials: 'include'` 以沿用客户端访问凭据。日后更新前端静态脚本时，建议更换带版本参数的 URL 以免客户端复用旧缓存（具体写法可参考[NAS 便笺的请求实现](https://github.com/zhao0349/xmhub-quicknote/blob/main/ui/note.js)）。

在路由参数传递方面，例如请求 `GET /api/extensions?keyword=PNG` 时，Hub 会完整把 `keyword=PNG` 送入后端 WSGI 的 `environ["QUERY_STRING"]`，分页游标、重名参数及空值参数均可正常透传；但原生与局域网入口保留了固件自用的 `token`、`stok` 参数名，开发插件时请避开这两个字段名，同时 Hub 也会自动滤除包含控制字符的键值并拒绝总长度超过 8192 字节的查询串。

状态与业务数据的存放请严格遵循目录分离约定：使用环境变量 `XMHUB_STATE_DIR`（默认指向 `/data/backup/plugins/<id>/state`）存放可重建的配置与状态，使用 `XMHUB_DATA_DIR`（默认指向 `/data/backup/plugins/<id>/data`）存放需要留给机主的数据；正常升级、同 `dataVersion` 降级、默认卸载和重装都会完好保留这两个目录。其中 `--clean-config` 仅清理 `XMHUB_STATE_DIR`，`--clean-all` 会一并清理 `XMHUB_DATA_DIR`（当 `data/` 非空时须清至 `--clean-all` 才会重置数据版本水位）。至于大型媒体文件等业务产出，则应引导保存在机主明确选定的数据池目录中，并在卸载时遵守不误删用户数据的原则。

若插件同时包含 Python 后端与随包分发的独立二进制（如 Go、Rust 或静态构建程序）并打算共用 SQLite WAL 数据库，须格外注意小米 NAS 的固件特性：宿主机 `/usr/lib/libsqlite3.so.0` 会将 WAL `-shm` 改写到粘滞位目录 `/dev/shm/sqlite-shm-%x-%x`，并在 `fs.protected_regular = 1` 下拦截 `root` 访问非 `root` 属主的既有 `-shm` 文件；与此同时，独立二进制内嵌的上游 SQLite 仍使用同目录 `<db>-shm`。混合使用两者会同时引发只读报错与 `-shm` 锁分裂风险。建议保持由单一进程独享或由内嵌相同 SQLite 的组件统一代理全部数据库读写，避免跨驱动、跨 UID 混用 WAL 库。

从 SDK 1.6.2 起，预览和受管服务都可并发处理请求，WSGI 后端收到的 `wsgi.multithread` 为 `True`。请妥善同步共享状态。在本机预览地址打开 `/healthz`，可查看 `deferUpdate` 和最近一次用户活动时间。按 `Ctrl+C` 停止预览时也会先执行 `begin_shutdown()`，等在途请求结束后再执行 `shutdown()`。

在本地开发阶段，`dev` 命令会同时拉起前端页面与后端服务，仅监听开发机回环地址，并使用项目内的 `.xmhub-dev/` 保存测试样本；按 `Ctrl+C` 结束调试即可执行打包。机主在开启开发者模式后，既可以在「自定义安装 → 手动安装」上传 `.mihub` 试装，也可以直接上传包结构相同的 `.zip` 开发压缩包（源码目录本身仍应先通过 `pack` 打好包再上传）。版本迭代时记得递增插件的补丁版本号再打包，正式发布前务必用同一签名身份完整演练一遍覆盖安装、沿用已有数据、卸载以及重装流程。[手动安装规则](DEPLOYMENT.md#手动安装第三方插件)

### 日志与故障诊断

在 Hub 托管的插件服务中，将关键诊断事件逐行输出到标准错误流（`stderr`）即可；子进程若沿用该服务的标准错误流，同样适用。Hub 已按受管服务收集本机日志，无需接入额外的库、HTTP 上报接口或日志文件目录。Python、Go 以及其他语言均可使用以下约定：

- 每条事件一行，建议采用 `event=... stage=... code=...` 的键值形式；如需区分严重级别，可在行首使用 syslog 优先级前缀（`<6>` 信息、`<4>` 警告、`<3>` 错误）。
- 服务启动与停止、重要操作的开始和结果、主动返回失败、重试以及最终失败是主要记录点。失败时应指出业务阶段和稳定错误代码，必要时附重试标记或本地生成的随机操作 ID。正常请求、逐个文件进度及持续轮询不必逐条记录。
- 不记录访问凭据、请求头或请求体、完整 URL、云端返回正文、账号和用户文件名等敏感内容。使用固定事件与错误代码、计数和耗时，而不是直接转储异常文本或业务对象。Hub 导出时会再做脱敏，但不能替作者保证任意日志内容均安全。

例如，在 Python 后端捕获上游超时并准备重试的分支中：

```python
import sys

print("<4>event=sync_failed stage=fetch code=UPSTREAM_TIMEOUT retryable=true",
      file=sys.stderr, flush=True)
```

Go 可用 `fmt.Fprintln(os.Stderr, "<4>event=sync_failed stage=fetch code=UPSTREAM_TIMEOUT retryable=true")`，其他语言同理。在本地 `dev` 预览中，这些事件可直接在启动终端查看；部署后由 systemd 收入该插件的 unit 日志。SDK 还会记录启动、停止、网关鉴权失败与调用 WSGI 后端时的未捕获异常，新 SDK 对后端主动返回的 HTTP 5xx 也会记录状态码作为兜底，但只有作者知道具体的业务阶段和失败原因。

请机主在 Hub 的插件诊断入口选取该插件，复现问题后导出最近的脱敏日志供你分析；分享前仍应人工核对。旧版本若只支持全局诊断，分享前请提取本插件相关信息，不要将整份全机报告公开发送。日志受时间窗口、条数和字节数限制；首次安装失败后若受管状态已回滚，报告可能只含 Hub 的安装失败记录。Hub 不读取插件自行保存的任意路径或独立服务的日志，不保证 journal 跨整机重启保留。请保留 SDK 默认生成的 `xmhub-<id>.service` 单元名称；自定义非标准单元仍可安装，但单插件诊断只提供版本，不读取该单元状态或日志。已有插件使用标准错误流输出即可，不需要更换包格式或迁移数据。

Hub 的全局日志设置仅自动控制采用 Hub 公共 Python 日志工具的内置服务，不强制覆盖第三方自己的日志器。作者若愿意支持统一日志级别，可在运行环境明确提供 `XMHUB_LOG_SETTINGS_FILE` 时读取该文件的 `level`（例如 `{"level":"INFO","maxFileMiB":1}`），普通独立插件默认不提供此变量，缺失或读取失败时使用 INFO，不主动探查 Hub 私有目录；只接受 DEBUG、INFO、WARNING、ERROR、CRITICAL 五种级别，并按自身需要在启动或后续操作时刷新。非 root 子进程可由作者的主服务传递级别，不必修改目录权限。该设置中的容量只管理 Hub 持久日志，不要求第三方建立额外文件或持久保存 DEBUG。

## 签名并运行独立软件源

每位发布者都应妥善保管自己独立的长期 ECDSA P-256 私钥，务必将密钥文件生成在插件仓库目录之外，切勿提交入库。在插件仓库目录下依次执行以下命令即可完成密钥生成、签名打包与索引生成（其中 `catalog` 命令传入的 `.mihub` 路径以 `pack` 实际输出的文件名为准，文件名里已自动带上插件 ID 和版本号）。同时记得记下输出中的公钥 DER SHA-256 指纹，并在独立的发行说明中公布，方便机主订阅软件源时进行核对。

```sh
python ../xmhub-plugin.pyz keygen --private ../source-keys/private.pem --public ../source-keys/public.pem
python ../xmhub-plugin.pyz pack . --key ../source-keys/private.pem --out dist
python ../xmhub-plugin.pyz catalog dist/garden-search-0.1.0.mihub --key ../source-keys/private.pem --out source-index
```

从 SDK 1.6.2 起，`keygen`、`pack --key`、`catalog --key` 和 `publish --key` 与[下载脚本](#获取-sdk)使用相同的 OpenSSL 备用路径和权限检查规则。若找不到可用的 OpenSSL，请核实安装位置和权限，或将可信程序所在的目录加入 `PATH`。

运行 `catalog` 时需传入当前希望上架的全部安装包列表，工具会直接从这些实际附件解析条目并校验签名；输出目录必须事先为空，生成内容包括 `catalog.json`、`catalog.json.sig`、`source-public.pem` 与 `icons/<id>.png`（同一份清单内插件 ID 不得重复）。请先上传新包附件并确认匿名下载可达，再公开更新对应的签名清单和图标：

- **基于 GitHub 托管软件源**：将 `catalog` 生成的输出文件放进自己仓库的 `catalog` 分支根目录，各版本的包则以 `<id>-<version>.mihub` 命名上传到对应的 `plugin-<id>-v<version>` Release；机主添加订阅时，填入 `https://raw.githubusercontent.com/<owner>/<repo>/catalog/catalog.json` 即可。
- **基于其他 HTTPS 静态站点托管**：将上述输出文件置于同一目录下，并把安装包统一放进其子目录 `assets/<id>-<version>.mihub`。

机主订阅你发布的软件源并安装插件后，卡片会标注来源名称，从卡片打开「插件信息」即可核对安装来源与完整公钥指纹；后续每当你发布同一插件的更高版本，机主便能从同一条插件条目直接在线升级。需要注意，Hub 本体与内置第一方插件独立发版，但共用同一枚项目发行公钥；外部软件源则各自使用机主订阅时确认的发布者公钥，互不混用。

### 从 GitHub Actions 发布单个插件

请在 SDK 1.6.2 正式发布后启用。先从 [Hub 的发行页](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases)进入 `sdk-v1.6.2` 对应的源码，打开该标签源码中的 `.github/workflows/publish-extension.yml`，确认文件存在后，再按[获取 SDK](#获取-sdk)验签这一版的两个附件。若任一条件不满足，请沿用 SDK 1.6.1 和上面的手动流程，不要修改旧标签。

1. 用验签后的发行包执行 `init`。`static` 和 `wsgi` 项目都会生成 `.github/workflows/release.yml`。已有项目可在空目录初始化一个模板，只复制这个文件，保留原有的插件身份和软件源公钥。
2. 确认文件中的 `uses` 固定为 `zhao0349/xiaomi-nas-plugin-hub/.github/workflows/publish-extension.yml@sdk-v1.6.2`，`sdk_version` 为 `'1.6.2'`。升级时同步改动这两处，先检查新标签下的文件和签名附件，不能使用浮动分支。
3. 在插件仓库的 **Settings → Secrets and variables → Actions** 中配置 `PLUGIN_SOURCE_SIGNING_KEY`，值为本软件源的长期 P-256 私钥。已有源须沿用原密钥。递增 `plugin.json` 的插件版本，合入 `main` 后，选择 **Actions → 发布插件 → Run workflow**，分支选 `main`。

工作流只检出插件仓库，先核对 Hub 发行公钥的指纹、SDK 分离签名和包内版本，再读取插件私钥。它会签名并发布 `.mihub`，匿名回读附件确认一致，最后更新同仓库的 `catalog` 分支。请在 Release 和 `catalog/catalog.json` 核对新版本。中断后可在同一提交重跑，已上传的合法附件会复用。不要用新提交覆盖旧版本。
