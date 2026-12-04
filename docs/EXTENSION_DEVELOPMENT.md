# 独立插件开发与发布

Hub 1.3.2 起可根据已安装插件的描述注册市场入口、原生固定入口和服务。作者在自己的仓库维护插件代码。机主信任发行源后，Hub 用该源的公钥同时验证目录和安装包。插件以 NAS 本地服务运行，安装前应核对来源、签名身份与用途。

## 从独立目录开始

[录像容量计算器](https://github.com/zhao0349/xmhub-storage-calculator) 展示了如何接入已有静态网页。[NAS 便笺](https://github.com/zhao0349/xmhub-quicknote) 提供独立 Python 后端、持久化文件和网页。两个项目各有自己的版本、签名身份和发行清单。可复制其中一个作为起点，替换插件标识、数字 ID、端口、源码地址、作者、说明和图标。

开发机需要 Python 3.11 或更高版本，签名时还需要 OpenSSL。首次从包含此工具的 Hub 源码构建 `.pyz`。之后可将这个文件复制到其他开发机，直接处理任意位置的插件项目。示例中的命令分别在 Hub 仓库与插件仓库运行。

```sh
# 在 Hub 仓库构建开发工具
python scripts/build_plugin_sdk.py --output /tmp/xmhub-plugin.pyz

# 在插件仓库检查描述，构建本地手动安装包
python /tmp/xmhub-plugin.pyz check .
python /tmp/xmhub-plugin.pyz dev . --port 8000
python /tmp/xmhub-plugin.pyz pack . --unsigned --out dist
```

插件根目录包含以下内容。

| 路径 | 用途 |
| --- | --- |
| `plugin.json` | 声明下表中的身份、版本、兼容性和注册资源 |
| `ui/index.html` | 打开后显示的网页。样式、脚本与 API 请求使用相对 URL |
| `backend/app.py` | 可选。导出 WSGI `application(environ, start_response)`，接收功能路径 `/api/…` |
| `icon.png` | 正方形 PNG，最大 2 MiB |
| `LICENSE` | 插件自身的许可证，随包分发 |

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

用 `XMHUB_STATE_DIR` 保存可重建配置，用 `XMHUB_DATA_DIR` 保存需要留给机主的数据。默认位置分别为 `/data/backup/plugins/<id>/state` 和 `/data/backup/plugins/<id>/data`。普通升级、默认卸载和重装均保留这些内容。作者应将大型媒体等业务数据放在机主明确选择的目录，并在卸载时遵循插件的数据保留约定。

`dev` 同时预览网页和后端，只监听开发机回环地址，使用项目内 `.xmhub-dev/` 保存开发样本。按 Ctrl+C 退出后即可打包。机主开启开发者模式后，通过市场菜单的「手动安装」上传并核对预览。开发模式的文件选择器也接受使用相同包结构的 `.zip` 文件；源代码目录应先用 `pack` 打包。开发时提高插件补丁号再打包；正式发布前用同一签名身份演练覆盖安装、读取已有数据、卸载和重装。[手动安装规则](DEPLOYMENT.md#手动安装第三方插件)

## 签名并运行独立软件源

每个发布者保管自己的长期 ECDSA P-256 私钥。首次在仓库外生成密钥。记录命令输出的公钥 DER SHA-256 指纹，让机主在添加源时能够独立核对。发布者可以将公钥和指纹放在独立发行说明中。

```sh
python /tmp/xmhub-plugin.pyz keygen --private ../source-keys/private.pem --public ../source-keys/public.pem
python /tmp/xmhub-plugin.pyz pack . --key ../source-keys/private.pem --out dist
python /tmp/xmhub-plugin.pyz catalog dist/quicknote-0.1.0.mihub --key ../source-keys/private.pem --out source-index
```

`catalog` 接收希望上架的完整安装包列表，从实际附件恢复条目并校验签名。输出目录须为空，包含 `catalog.json`、`catalog.json.sig`、`source-public.pem` 和 `icons/<id>.png`。同一清单内插件 ID 唯一。将新包上传并确认可下载后，再公开相应签名清单和图标。

- GitHub 源可将上述输出置于自己的 `catalog` 分支根目录。每个包放在 `plugin-<id>-v<version>` 对应 Release，名称为 `<id>-<version>.mihub`。用户添加 `https://raw.githubusercontent.com/<owner>/<repo>/catalog/catalog.json`。
- 其他 HTTPS 静态站点可将上述输出放在同一目录，包放在其 `assets/<id>-<version>.mihub` 下。
- 独立仓库可复用[发布插件工作流示例](https://github.com/zhao0349/xmhub-quicknote/blob/main/.github/workflows/release.yml)。它读取仓库的 `PLUGIN_SOURCE_SIGNING_KEY` Secret，从固定提交构建 SDK，根据主分支的 `plugin.json` 签名、发布单插件 Release 并回读附件，最后更新本仓库的签名清单。重跑时使用已上传的签名附件。该工作流用于每个来源只提供一款插件的仓库。

开启来源后，在市场安装插件，确认来源与签名指纹；发布同一插件更高版本后从同一条目更新。Hub 本体、内置源和外部源分别维护自己的签名身份。
