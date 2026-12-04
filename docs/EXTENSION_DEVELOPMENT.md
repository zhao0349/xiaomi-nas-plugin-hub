# 独立插件开发与发布

Hub 1.3.2 起可根据已安装插件的描述注册市场入口、原生固定入口和服务。作者在自己的仓库维护插件代码。机主信任发行源后，Hub 用该源的公钥同时验证目录和安装包。插件以 NAS 本地服务运行，安装前应核对来源、签名身份与用途。

## 创建、预览和首次安装

开发机需要 Python 3.11 或更高版本，验签和签名需要 OpenSSL。按[获取 SDK](#获取-sdk)把工具放在开发目录，命名为 `xmhub-plugin.pyz`。下列命令在 Windows PowerShell、Linux 和 macOS 上均可执行。

1. 新建一个插件项目。示例使用带查询页面的 Python 服务，把作者、源码地址、ID、固件数字 ID 和端口替换为自己的值。纯网页项目选 `--template static`。

   ```sh
   python ./xmhub-plugin.pyz init ./garden-search --template wsgi --id garden-search --plugin-id 59013 --port 19883 --author Developer --source https://github.com/example/garden-search
   python ./xmhub-plugin.pyz check ./garden-search
   python ./xmhub-plugin.pyz dev ./garden-search --port 8000
   ```

2. 在浏览器打开 `http://127.0.0.1:8000/`，输入 `PNG` 并点击「查询」，应只看到「PNG · 图片」。静态模板在浏览器中筛选；WSGI 模板把 `keyword=PNG` 发给 `backend/app.py`。按 Ctrl+C 结束预览，再构建供机主手动安装的开发包。

   ```sh
   python ./xmhub-plugin.pyz pack ./garden-search --unsigned --out ./garden-search/dist
   ```

3. 在已授权开发者模式的 NAS 上，打开市场菜单的「自定义安装 → 手动安装」，选择生成的 `.mihub`。核对版本、身份和安装影响，确认后从市场卡片打开插件。
4. 要建立公开源，将插件项目推送到 `--source` 指定的仓库，复制[样板发布工作流](https://github.com/zhao0349/xmhub-quicknote/blob/main/.github/workflows/release.yml)。按[签名并运行独立软件源](#签名并运行独立软件源)生成该源的密钥，把私钥保存在仓库的 Actions Secret `PLUGIN_SOURCE_SIGNING_KEY` 中，运行主分支的发布工作流。机主开启开发者模式后，在「自定义安装 → 自定义源」输入清单地址，核对公钥指纹并添加，再从该源安装。已用同 ID 侧载未签名包的设备须先默认卸载该包以切换发行身份。

也可以从[录像容量计算器](https://github.com/zhao0349/xmhub-storage-calculator)或[NAS 便笺](https://github.com/zhao0349/xmhub-quicknote)复制完整项目，修改 `plugin.json` 的身份、版本和注册资源后，从第 1 步的 `check` 命令开始。

## 获取 SDK

**正式下载。** [Hub v1.3.2 发行页](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/tag/v1.3.2) 提供已签名的 SDK 元数据和工具。将[该版本的下载脚本](https://raw.githubusercontent.com/zhao0349/xiaomi-nas-plugin-hub/v1.3.2/scripts/download_plugin_sdk.py)保存为 `download_plugin_sdk.py`，在开发目录执行以下命令。

```sh
python download_plugin_sdk.py 1.3.2 --output xmhub-plugin.pyz
```

发行流程从标签对应提交的 Git 对象读取 SDK 源码和模板，将两者打入工具。下载脚本从固定地址取得项目发行公钥，核对公钥指纹、元数据签名、文件名、版本和 SHA-256 后才写入指定位置，并显示来源提交和最低 Hub 版本。首次信任来自取得下载脚本的渠道。手动核验时，使用同一 Release 的 SDK、JSON 和分离签名，配合已核对指纹的 `repository-public.pem`。JSON 字段 `sourceCommit`、`minHubVersion` 和 `sha256` 分别记录来源提交、最低 Hub 版本和工具摘要。[发行公钥下载与指纹核对](INSTALL.md#1-下载并核对签名)

**从源码构建。** 在开发目录克隆本项目，检出包含本页的提交（可使用完整 SHA 固定版本），再从仓库提供的脚本生成工具。这一步不需要维护者签名密钥。

```sh
git clone https://github.com/zhao0349/xiaomi-nas-plugin-hub.git hub-sdk-source
python ./hub-sdk-source/scripts/build_plugin_sdk.py --output ./xmhub-plugin.pyz
```

## 项目布局

插件根目录包含以下内容。

| 路径 | 用途 |
| --- | --- |
| `plugin.json` | 声明下表中的身份、版本、兼容性和注册资源 |
| `ui/index.html` | 打开后显示的网页。样式、脚本与 API 请求使用相对 URL |
| `backend/app.py` | 可选。导出 WSGI `application(environ, start_response)`，接收功能路径 `/api/…` |
| `icon.png` | 正方形 PNG，最大 2 MiB |
| `LICENSE` | 插件自身的许可证，随包分发。SDK 生成的模板代码和图标采用 GPL-3.0-only；完全替换为自己的实现和素材后，可按实际许可更新此文件以及 `plugin.json` 的 `license` |

| 字段 | 要求 |
| --- | --- |
| `id`、`name`、`summary` | 稳定 ID 为 3 至 40 个小写字母、数字或连字符，首字符为字母或数字。显示名称最长 40 字符 |
| `version`、`minHubVersion` | 组件版本和最低 Hub 版本。此契约从 `1.3.2` 开始 |
| `architecture` | 纯网页和标准库 Python 使用 `any`，携带 RP05 原生二进制时用 `linux-arm64` |
| `author`、`source`、`license` | 作者、公开 HTTPS 源码页和许可证标识（例如 `GPL-3.0-only`） |
| `category` | `monitoring`、`container`、`backup`、`download`、`files` 或 `media` |
| `pluginId`、`port` | 固件注册的正整数应用 ID 和 1024 至 65535 的端口号。与已装应用冲突时安装会提示错误；实际业务连接使用 Unix socket |

## 运行、调试与升级

SDK 生成 `entry.type = unix-http` 的 bundle-v1 包。安装器管理程序目录 `/data/plugin/<id>/current`、systemd 服务、Nginx 配置、图标和固件入口。SDK 适配器从该插件专属的 `/run/xmhub-<id>/http.sock` 接收已经 Hub 认证的请求，`GET /healthz` 用于探活。后端可读取 `environ["REMOTE_USER"]` 取得已核验身份。入口支持 GET 与 POST。包内可直接读取随附资源。需要的解释器、二进制或其他库须符合目标固件环境，额外依赖由作者随包提供。

小米 Windows 客户端的微应用资源可能经本地 HTTPS 代理打开。需要调用后端的页面可在 HTML 中放置 `<meta name="plugin-base-path" content="__COMMUNITY_BASE_PATH__">`，让 Hub 注入实际入口路径。将该路径下的 API 地址相对于宿主提供的 HTTP(S) `window.__MICRO_APP_PUBLIC_PATH__` 解析，普通浏览器可使用 `document.baseURI`。向本插件入口发起 `fetch` 时使用 `credentials: 'include'` 以沿用客户端的访问凭据。更新静态脚本时更换其版本化 URL，可参照[便笺的请求实现](https://github.com/zhao0349/xmhub-quicknote/blob/main/ui/note.js)。

例如，`GET /api/extensions?keyword=PNG` 会把 `keyword=PNG` 交给 WSGI 的 `environ["QUERY_STRING"]`。分页游标、重复参数和空值也可使用。原生和局域网入口保留固件的 `token`、`stok` 字段名，业务参数请另行命名；Hub 会滤除带控制字符的键值，并拒绝超过 8192 字节的查询串。

用 `XMHUB_STATE_DIR` 保存可重建配置，用 `XMHUB_DATA_DIR` 保存需要留给机主的数据。默认位置分别为 `/data/backup/plugins/<id>/state` 和 `/data/backup/plugins/<id>/data`。普通升级、默认卸载和重装均保留这些内容。作者应将大型媒体等业务数据放在机主明确选择的目录，并在卸载时遵循插件的数据保留约定。

`dev` 同时预览网页和后端，只监听开发机回环地址，使用项目内 `.xmhub-dev/` 保存开发样本。按 Ctrl+C 退出后即可打包。机主开启开发者模式后，在「自定义安装 → 手动安装」中上传并核对预览。开发模式的文件选择器也接受使用相同包结构的 `.zip` 文件；源代码目录应先用 `pack` 打包。开发时提高插件补丁号再打包；正式发布前用同一签名身份演练覆盖安装、读取已有数据、卸载和重装。[手动安装规则](DEPLOYMENT.md#手动安装第三方插件)

## 签名并运行独立软件源

每个发布者保管自己的长期 ECDSA P-256 私钥。在插件仓库目录执行以下命令，将密钥生成到仓库外。`catalog` 命令中的 `.mihub` 路径使用上一步 `pack` 实际输出的文件名，其中包含插件 ID 和版本。记录命令输出的公钥 DER SHA-256 指纹，让机主在添加源时能够独立核对。发布者可以将公钥和指纹放在独立发行说明中。

```sh
python ../xmhub-plugin.pyz keygen --private ../source-keys/private.pem --public ../source-keys/public.pem
python ../xmhub-plugin.pyz pack . --key ../source-keys/private.pem --out dist
python ../xmhub-plugin.pyz catalog dist/garden-search-0.1.0.mihub --key ../source-keys/private.pem --out source-index
```

`catalog` 接收希望上架的完整安装包列表，从实际附件恢复条目并校验签名。输出目录须为空，包含 `catalog.json`、`catalog.json.sig`、`source-public.pem` 和 `icons/<id>.png`。同一清单内插件 ID 唯一。将新包上传并确认可下载后，再公开相应签名清单和图标。

- GitHub 源可将上述输出置于自己的 `catalog` 分支根目录。每个包放在 `plugin-<id>-v<version>` 对应 Release，名称为 `<id>-<version>.mihub`。用户添加 `https://raw.githubusercontent.com/<owner>/<repo>/catalog/catalog.json`。
- 其他 HTTPS 静态站点可将上述输出放在同一目录，包放在其 `assets/<id>-<version>.mihub` 下。
- 独立仓库可复用[发布插件工作流示例](https://github.com/zhao0349/xmhub-quicknote/blob/main/.github/workflows/release.yml)。它读取仓库的 `PLUGIN_SOURCE_SIGNING_KEY` Secret，从固定提交构建 SDK，根据主分支的 `plugin.json` 签名、发布单插件 Release 并回读附件，最后更新本仓库的签名清单。重跑时使用已上传的签名附件。该工作流用于每个来源只提供一款插件的仓库。

开启来源后，在市场安装插件，确认来源与签名指纹；发布同一插件更高版本后从同一条目更新。Hub 本体、内置源和外部源分别维护自己的签名身份。
