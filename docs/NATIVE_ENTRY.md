# 原生入口机制与契约

本文件说明本项目如何在不改写小米固件用户插件列表（`<uid>.list`）与共享目录缓存（`server.list`）的前提下，将社区插件市场及机主按需固定的受管插件安全地投射到小米客户端，并写明网关路由、撤下边界与验收要点。相关固件限制见 [`RUNTIME_CONSTRAINTS.md`](RUNTIME_CONSTRAINTS.md)，整体入口演进见 [`ROADMAP.md`](ROADMAP.md)。

## 1. 读取层投影机制（零侵入原厂目录）

小米固件 `luci.function.NasPluginCenter` 依赖底层 `plugincenter -u <user> list` 生成市场与桌面/首页应用清单，用 `-p <plugin> info` 拉取插件详情；请求先由固件 CGI 完成证书或令牌校验，再把通过验证的 `USER`、`MIUID` 环境变量向后传递。

为防止原厂同步云端清单时把未在小米市场登记的条目判定“已下架”并执行 `uninstall_offline`，本项目通过独立 Nginx 配置精确拦截 `plugin_list`、`plugin_control`、`get_app_list`、`get_open_history` 四个请求交由 [`adapters/hub-store/native-api.cgi`](../adapters/hub-store/native-api.cgi)，先复用原厂 LuCI 控制器完成身份认证，再由 [`adapters/hub-store/native-read.lua`](../adapters/hub-store/native-read.lua) 在读取返回前按条件做聚合投影：

- **只读叠加、不写回官方文件**：保留原厂 `plugincenter` 输出的所有官方插件与系统状态（包含 `install`、`upgrade`、`system` 标识），仅在命中已授权机主账户的请求中动态注入本项目入口；官方市场更新及官方应用的启停/安装/卸载仍完全交由原厂链路。
- **跨端元数据分类一致性**：接口详情（`info`）与列表共享同一份描述符，页面地址采用 hash 路由（`/index.html#/`）并配套对应 `src/ui/config`；全端（`DEV_TYPE` 1/2/3/4）在 `get_app_list` 中均将社区市场与已固定投影标记为 `removable = true`，使手机端归入「应用市场」栏目而非「基础应用」，同时避免桌面端将 `get_app_list` 与 `plugin_list` 拼到首页时出现重复入口；`plugin_list` 与 `plugin_control("info")` 仍保持 `removable = false` 且服务端拒绝原生卸载。
- **受管插件按需原生投影**：
  - 除统一社区市场入口 `pluginhub` 外，`native-read.lua` 还会读取 `/data/plugin/plugin-hub/native-projections.json`（权限 `0644`），将机主主动固定的受管插件一并投射到官方应用列表；如果该文件丢失或无法解析，读写层自动降级为仅显示 `pluginhub`，不拖垮官方插件市场。
  - **对外入口键只使用 ASCII 字母数字（`^[A-Za-z0-9]+$`）**：统一市场键名为 `pluginhub`，第一方业务插件固定为 `xmhub` 拼接内部 ID（例如 `xmhubpcbackup`），数值 `id` 与 `sortid` 为 `11101–11109`。RP05 `1.0.9.464` 的 HTTP 控制器会在进入读取扩展前校验键名正则，旧键中的下划线会导致 `info` 请求虽返回 `code=0` 却无 `data`，致使 Windows 桌面「打开」按钮误跳下载安装。
  - **外部插件声明 `entry.type = unix-http`**：Hub 会根据包内数字 `pluginId` 生成固件入口键 `xmhubapp<pluginId>`（例如 `20481` 对应 `xmhubapp20481`）。首次安装后 Windows 客户端下次读取启动清单即可取得窗口信息，后续升级必须沿用同一数字 ID。此外，`12001–12999` 号段保留给下方自定义 Web 应用卡片使用，声明 `entry.type = unix-http` 的外部 `.mihub` 安装包不得占用该号段及已创建的卡片键名。
  - **自定义 Docker / 本地 Web 应用卡片（`xmhubweb12001`–`xmhubweb12999`，上限 64 张）**：机主完成管理会话认证后（无需开启开发者模式），可在 Hub 页面自动扫描 Docker Engine 监听端口或填写 `127.0.0.1` 本地端口创建卡片，配置与 256×256 PNG 图标持久化保存于 `web-apps.json` 与 `webapp-icons/`。创建与固定状态直接汇总写入 `native-projections.json` 与 `desktopLaunchers`，无需改动 [`adapters/hub-store/native-read.lua`](../adapters/hub-store/native-read.lua) 即可同步呈现到小米客户端桌面与市场列表。
  - **默认不固定与生命周期同步**：业务插件刚安装时默认关闭原生投影（`nativeProjected: false`），机主可通过 Hub 页面开关（`POST /api/native-projection`）或 CLI（`python3 -m hub.cli projection <list|enable|disable>`）按需固定；常规升级保留用户固定偏好，卸载或选择带配置清理（`clean_mode != "none"`）时同步清理投影状态；开机恢复（`boot-restore.sh`）会自动补全丢失图标并重写 `native-projections.json`。
- **账号与管理隔离**：非白名单成员或家人账号看到的是原封不动的小米官方列表；受管入口均禁止走固件原生 `plugin_control` 发起卸载或升级，生命周期完全留在 Hub 内管理。
- **严守固件零侵入边界**：不修改原厂 `/etc/config/plugin`、官方签发公钥或 Lua 源码，不靠后台轮询刷写 `server.list` 保活。

## 2. 页面桥接、桌面首击加载与权限隔离

手机从固定图标打开插件时走 `/plugin/<uid>/xmhub<插件 ID>/`，从社区插件市场进入时走 `/plugin/<uid>/pluginhub/`，两种入口在页面中均识别为「小米手机端」；当 WebView 仅暴露宿主外壳地址时，工作台可从网关注入的 `plugin-base-path` 识别当前入口。Windows 微应用入口识别为「小米桌面客户端」，直接访问局域网面板则识别为「局域网直连」。

- **通配路由与 FCGI 认证**：`/etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf` 为 `pluginhub` 与全部预设 `xmhub<id>` 静态匹配前缀配置代理，请求经 [`adapters/hub-store/native-page.cgi`](../adapters/hub-store/native-page.cgi) 走固件统一的 FCGI `NAS_AUTH_METHOD=3` 鉴权；因此机主固定或取消固定入口无需重载 Nginx。对于自定义 Web 应用卡片，静态 Nginx 规则额外在 FastCGI `page_location` 之前匹配 `^/plugin/u?<uid>/xmhubweb[0-9]+/app(?:/|$)`，直接把浏览器与客户端子路径流量和 WebSocket 升级转发到 `/run/xiaomi-plugin-hub/webapp-proxy.sock`。
- **按投影状态实时放行**：[`hub/native_entry.py`](../hub/native_entry.py)（`page_request()`）只信网关校验后的 `USER` 变量（忽略任何客户端自报账号头），核查通过后再决定转发：访问 `xmhub<id>` 时额外要求插件已安装且 `nativeProjected: true`，否则直接返回 `404`；`/config` 请求由网关直接按描述符响应，其余资源与 API 请求附带对应插件 `gateway-proxy-token` 经独立 Unix Socket 转发到业务后端。针对已固定的 `xmhubweb<id>`，直接访问 `/config` 或直接穿透 `/app` 会返回 `403`，薄外壳首页（`/index.html`）则在验证机主身份后签发绑定 `user_id`、`key`、`epoch` 与过期时间的 HMAC-SHA256 会话凭证 `xmhub_webapp_<id>`（12 小时有效、剩余不足 6 小时滑动续期），并按卡片所选的「标准反代（`proxy_direct`）」、「重写 `<base>` 反代（`proxy_rewrite_base`）」或「局域网引导（`redirect`）」模式完成后续载入与局域网提示。
- **外部插件专用代理与会话隔离**：外部插件在市场通过 `/apps/<id>/`、在固定入口通过 `/plugin/<uid>/xmhubapp<pluginId>/` 访问；网关会把两条路径统一映射到 `/run/xmhub-<id>/http.sock`，让上游收到规范化的 `/plugin/u<uid>/<id>/` 路径和已认证的机主 ID。SDK 运行时适配器会同时核对机主身份和当前插件专用的网关凭据，验证通过后再剥离透传请求头并把 `REMOTE_USER` 交给插件的 WSGI 业务代码；Hub 自身的会话 Cookie、会话头与 CSRF 令牌均留在网关侧不透传。
- **第三方原片播放**：声明 [`media.file.v1`](EXTENSION_MEDIA.md) 的已签名插件通过 Hub 保留端点 `/_hub/media/*` 申请播放；所有 App 媒体请求仍逐次经固件 FastCGI 核对机主，再经固定 `X-Accel-Redirect` 转入常驻 Hub 服务验证播放授权并优先以 `sendfile` 输出区间字节，独立局域网面板则逐次校验原会话。该路径不授予插件 NVR 凭据、通用反向代理或任意文件读取权限。
- **客户端分端导航适应**：Windows 桌面客户端原生微应用（`micro-app`）通过 `__MICRO_APP_PUBLIC_PATH__` 解析静态资源基址，同时隐藏各插件顶栏左上角「返回插件市场」按钮以避免 `_self` 跳转顶掉宿主框架；手机端 WebView、局域网面板与 Hub 内嵌跳转保持返回市场按钮可用。
- **Windows 桌面端首击直开机制**：官方客户端 `1.0.9.212` 使用 `plugin_list` 渲染已固定图标，真正点击开窗时却用同一个数值 ID 去查询登录时拉取的 `get_app_list`。为此，Hub 会在机主的桌面启动清单中预先列齐内置签名目录中可固定的一方插件的 `id`、名称、图标和启动地址：未固定条目在启动清单里标为 `installed=false`，所以在桌面、市场和搜索里依然不可见；一旦机主从其他页面或终端点下固定，桌面上立刻出现图标并支持首次直接打开（独立页面与 API 访问仍在每次请求时核对实际固定状态）。
- **升级后桌面旧会话的刷新限制**：升级前就已经一直开着的桌面客户端仍保留着旧启动清单，需要完整重开一次客户端或在当前会话里从官方「应用市场」进过任意插件以触发清单更新，之后新固定的插件才可支持首击直接打开。
- **多插件独立会话**：社区插件市场与既有第一方业务插件各自签发并校验独立会话 Cookie 与 CSRF 令牌，互不透传、互不共享。
- **访问白名单（`/data/plugin/plugin-hub/native-access.json`，权限 `0600`）**：包含机主 `user_id` 与允许名单 `allowed_users`（仅限单机主，不作多用户授权工具推广）；注意原厂展示层投影与后台服务访问控制各自独立校验，改动白名单后须重启 `xiaomi-plugin-hub.service` 生效。

## 3. 部署资源清单与撤下边界

Hub 原生入口与恢复组件的部署、升级及修复统一由 `sh scripts/deploy.sh install|upgrade|repair` 调度（内部持 `/run/lock/xiaomi-plugin-hub-deploy.lock` 锁并用选定的信任锚验签后调用 [`hub/native_entry.py`](../hub/native_entry.py)，测试时可用 `--root` 隔离目录）；`python3 -m hub.native_entry` 命令现在只保留 `--withdraw`（可选 `--clean-security` / `--remove-trust-anchor`）供撤下入口使用，未传 `--withdraw` 的 CLI 调用一概拒绝。

| 宿主机路径 | 用途说明 |
| :--- | :--- |
| `/data/plugin/plugin-hub/current/` | Hub 运行时代码、前端网页与网关脚本 |
| `/data/plugin/plugin-hub/catalog/` | 经验签保存的公开签名目录（不含私钥） |
| `/data/plugin/plugin-hub/trusted-repository-public.pem` | 首次安装验签后固定的发行公钥（`0644`）。来源可为机主指定的公钥或指纹、显式采信的自建目录公钥，或安装器内置的官方指纹（配置后）。升级与恢复沿用该公钥 |
| `/data/plugin/plugin-hub/native-entry.json` | Hub 入口（`pluginhub`）元数据（`0644`） |
| `/data/plugin/plugin-hub/native-projections.json` | 已固定插件、已安装外部插件及自定义 Web 卡片的投影与桌面启动条目（`0644`） |
| `/data/plugin/plugin-hub/web-apps.json` 与 `webapp-icons/` | 自定义 Web 应用卡片配置（`0600`）与 `256×256` PNG 源图标（`0755` / `0644`） |
| `/data/plugin/plugin-hub/native-access.json` | 机主访问白名单（`0600`） |
| `/data/plugin/plugin-hub/gateway-proxy-token` 及运行期认证文件 | 网关代理凭据、会话签名密钥与密码哈希（`0600`） |
| `/run/xiaomi-plugin-hub/webapp-proxy.sock` | Hub 标准库异步反向代理监听套接字，承载已固定 `xmhubweb<id>/app/` 代理与 WebSocket 转发 |
| `/etc/systemd/system/xiaomi-plugin-hub.service` | 社区市场后端服务 unit |
| `/etc/systemd/system/xiaomi-plugin-hub-restore.service` | 受管插件开机恢复 unit（设备仍有受管插件状态时撤下入口保留该项） |
| `/etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf` | 四个精确 API、`pluginhub` / `xmhub<id>` 与 `xmhubweb<id>/app/` 反代配置 |
| `/data/plugin/www/icon/pluginhub.icon` 与 `<iconName>` | 原生入口 PNG 图标（含 `xmhubweb*.icon`，开机恢复时按需补齐） |
| `/etc/cron.d/xiaomi-plugin-hub-restore` 与 `/data/plugin/plugin-hub/boot-restore.sh` | 开机自动恢复及每 2 分钟轻量 `restore.service` 巡检定时入口（含 `HOME=/`）与防重入恢复脚本 |
| `/etc/syshotplug/pool/50.xiaomi-plugin-hub` | 存储池 `ACTION=mounted` 异步恢复钩子（常规文件部署，避免 OTA 清理软链，仍有受管插件状态时保留） |

> **撤下边界**：执行下面命令**只撤销 Hub 原生入口及关联反代，不会卸载已装业务插件、清除账号密码或删除用户数据**。撤下会清理 `/data/plugin/www/icon/xmhubweb*.icon` 及所有已固定投影，同时完整保留 `web-apps.json` 与 `webapp-icons/` 配置及源图标，后续通过 `scripts/deploy.sh` 重装 Hub 时会自动重建投影并补回图标。若设备上仍保留着受管插件安装记录，`xiaomi-plugin-hub-restore.service`、对应 cron、`50.xiaomi-plugin-hub` 与 `boot-restore.sh` 也会保留以便重启或挂载恢复这些插件（各插件 `state/<id>.json` 的固定状态 `nativeProjected` 同样保留）。若要彻底卸载并清理受管插件，请使用 [`DEPLOYMENT.md`](DEPLOYMENT.md) 中的 `uninstall` 流程。

```sh
systemctl disable --now xiaomi-plugin-hub.service
cd /data/plugin/plugin-hub/current
python3 -m hub.native_entry --withdraw
systemctl daemon-reload
nginx -t && systemctl reload nginx
```

## 4. 关键验证要求

修改读取层 Lua 扩展、Nginx 规则或网关代理逻辑时，须结合离线回归与实机场景核验：

- **离线测试**：运行 [`tests/test_native_entry.py`](../tests/test_native_entry.py) 校验投影开关、通配路由鉴权、`allowed_users` 隔离与未固定返回 `404`；运行 [`tests/native_entry_firmware.lua`](../tests/native_entry_firmware.lua) 在仿真固件环境中验证 `plugin_control(info)`、`plugin_list` 与 `get_app_list` 的拼接去重与桌面客户端消费字段。
- **实机回归**：部署更新后，在已登录的小米 Windows 客户端上新固定一款插件，分别验证从「官方市场 → 打开」与从「桌面新固定图标首击进入」均直达工作台；同时核对升级前已固定插件与取消固定后的行为，并由机主在手机 App 端补充回归直开与官方应用/家人账号隔离状态（当前实机覆盖与边界见 [`VALIDATION.md`](VALIDATION.md#rp05-实机覆盖与边界)）。
