# 原生入口机制与契约

本文件说明本项目如何在不改写官方用户列表（`<uid>.list`）或共享目录缓存（`server.list`）的前提下，将受管入口投影至小米 NAS 原生客户端，并定义其身份边界、部署资源、原生入口撤下契约与验证要点。相关固件对账限制见 [开发与运行环境限制](RUNTIME_CONSTRAINTS.md)，后续独立原生入口投影演进规划见 [项目路线图](ROADMAP.md)。

## 1. 固件读取机制与读取层投影

小米固件 `luci.function.NasPluginCenter` 通过 `plugincenter -u <user> list` 生成市场列表与应用列表，通过 `plugincenter -u <user> -p <plugin> info` 查询详情；固件 CGI 在调用前完成证书或令牌认证并设置 `USER`、`MIUID` 等环境变量。

为规避官方目录刷新清理 `.list` 中外部条目的限制，本项目通过独立 Nginx 配置将 `plugin_list`、`plugin_control`、`get_app_list`、`get_open_history` 四个精确地址路由至 [`adapters/hub-store/native-api.cgi`](../adapters/hub-store/native-api.cgi)，复用原厂 LuCI dispatcher 与认证，再由 [`adapters/hub-store/native-read.lua`](../adapters/hub-store/native-read.lua) 在读取层按条件投影受管入口：

- **只读聚合、不改写官方列表**：保留 `plugincenter` 原始结果并仅在受权所有者请求中合并项目入口描述；原有 `system`/`install`/`upgrade` 筛选与客户端 URL 转换仍由固件完成。
- **元数据与分端分类一致**：`info` 与列表共用同一入口描述，页面入口使用 hash 路由（如 `/index.html#/`）并配套与 `frontend` 一致的 `src/ui/config`；针对桌面端（`DEV_TYPE` 2/3/4）与手机端（`DEV_TYPE` 1）区分列表分类元数据，避免桌面首页拼接 `get_app_list` 与 `plugin_list` 时出现重复入口。
- **第一方插件按需原生入口投影（P1-B，已通过离线与 CI 验证，待 RP05 实机验收）**：
  - 除统一市场入口 `pluginhub` 外，`native-read.lua` 同时读取 `/data/plugin/plugin-hub/native-projections.json`（权限 `0644`），将机主显式固定的第一方受管插件按相同 `DEV_TYPE` 规则在读取层投影至官方应用列表；若该文件缺失或损坏，自动降级为仅投影 `pluginhub`，不影响官方 `plugincenter` 输出。
  - **固定命名空间键**：第一方投影键固定采用 `xmhub_<id>`（`xmhub_devicemanager`、`xmhub_dockerctl`、`xmhub_pcbackup`、`xmhub_motrix`、`xmhub_webdav`、`xmhub_qbittorrent`、`xmhub_115sync`、`xmhub_aliyundrivesync`，对应 `id`/`sortid` 为 `11101–11108`），避免与小米官方应用及旧插件直接路由产生路径碰撞。
  - **默认关闭与生命周期联动**：插件安装时默认不投影原生入口（`nativeProjected: false`），机主可通过 Hub UI（`POST /api/native-projection`）或 CLI（`python3 -m hub.cli projection <list|enable|disable>`）按需固定或取消固定；正常升级保留既有固定状态，卸载或带清理重装（`clean_mode != "none"`）清除投影状态；开机恢复（`restore_managed`）自动补齐缺失的图标文件并重新同步 `native-projections.json`。
- **权限与生命周期隔离**：非白名单/家人账号沿用官方原始结果；官方目录刷新及官方应用安装、升级、卸载继续委托原厂处理程序；受管市场入口及 `xmhub_<id>` 投影入口均不开放固件原生 `plugin_control` 卸载/升级操作，生命周期由本项目独立管理。
- **零侵入固件核心**：不写入用户 `.list` 或共享 `server.list`，不修改固件原厂 Lua 文件、固件签名公钥或 `/etc/config/plugin`，也不依赖定时重写共享缓存保活。

## 2. 页面桥接与访问白名单

- **网关桥接认证与静态通配路由**：`/etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf` 静态匹配 `pluginhub` 与全部预设 `xmhub_<id>` 路径前缀，全部经 [`adapters/hub-store/native-page.cgi`](../adapters/hub-store/native-page.cgi) 走与官方 API 一致的 FCGI `NAS_AUTH_METHOD=3` 认证；固定或取消固定原生入口无需重载 Nginx。
- **按投影状态校验转发**：[`hub/native_entry.py`](../hub/native_entry.py)（`page_request()`）从网关认证后的 `USER` 读取账号（不采信客户端自报账号头），核对白名单后转发；访问 `xmhub_<id>` 时先校验对应插件已安装、启用了第一方 Socket 桥接且当前处于 `nativeProjected: true` 状态（未固定或已卸载时直接返回 `404`），`/config` 元数据直接由网关按投影描述符返回，其余静态与 API 请求携带目标插件专属 `gateway-proxy-token` 经独立 Unix Socket 转发至对应后端。
- **直开分端导航适配**：Windows 桌面客户端原生微应用（`micro-app`）直开时通过 `__MICRO_APP_PUBLIC_PATH__` 解析资源基址，并自动隐藏插件顶栏左上角「返回插件市场」按钮以避免 `_self` 跳转替换桌面宿主窗口；手机 App WebView、局域网面板与 Hub 内嵌模式保留返回市场能力。
- **独立会话隔离**：插件中心与各第一方业务插件均独立签发并校验自身会话与 CSRF 令牌，市场会话不转交给子插件，子插件不共享彼此凭证。
- **访问白名单文件契约**：保存于 `/data/plugin/plugin-hub/native-access.json`（权限 `0600`，真实账号值不入库）：
  - `user_id` 标识受管入口所有者，`allowed_users` 是现有认证实现所使用的访问白名单。
  - 当前产品仅支持机主访问，默认仅包含所有者，不将扩充白名单视为受支持的多用户功能；原生入口投影与实际访问授权是两个独立的判断过程（若变更该文件，须重启市场服务使后端重新加载）。

## 3. 部署资源与原生入口撤下契约

Hub 原生入口的首次部署、升级与修复统一通过 `sh scripts/deploy.sh install|upgrade|repair`（由 [`hub/deploy.py`](../hub/deploy.py) 完成带外信任锚核验与目录验签后调用 [`hub/native_entry.py`](../hub/native_entry.py) 执行部署，支持 `--root` 隔离目录验证）；直接以 CLI 调用 `python3 -m hub.native_entry --user-id <uid> --catalog <dir>` 时若设备尚未固定 `/data/plugin/plugin-hub/trusted-repository-public.pem` 将被拒绝（该 CLI 主要保留用于 `--withdraw` 撤下入口）。启动服务与重载 Nginx 前须先通过配置校验。

| 资源路径 | 用途 |
| --- | --- |
| `/data/plugin/plugin-hub/current/` | 本项目运行代码、Web 页面与 CGI 脚本 |
| `/data/plugin/plugin-hub/catalog/` | 经验签的公开签名目录（不含签名私钥） |
| `/data/plugin/plugin-hub/trusted-repository-public.pem` | 独立固定的仓库签名公钥信任锚（`0644`） |
| `/data/plugin/plugin-hub/native-entry.json` | 统一 Hub 原生入口元数据描述（`0644`） |
| `/data/plugin/plugin-hub/native-projections.json` | 当前已固定的第一方插件投影元数据集合（`0644`，按需同步） |
| `/data/plugin/plugin-hub/native-access.json` | 账号访问白名单（`0600`） |
| `/data/plugin/plugin-hub/gateway-proxy-token` 及运行期认证材料 | 网关代理共享令牌与会话签名材料（`0600`） |
| `/etc/systemd/system/xiaomi-plugin-hub.service` | 市场后端 systemd 服务单元 |
| `/etc/systemd/system/xiaomi-plugin-hub-restore.service` | 受管插件开机恢复 systemd 服务单元（仍存在受管插件状态时，撤下入口将予以保留） |
| `/etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf` | 四个精确 API 路由及 `pluginhub`/`xmhub_<id>` 原生页面反代配置 |
| `/data/plugin/www/icon/pluginhub.icon` 与各投影插件 `<iconName>` | 原生入口 PNG 图标（按 manifest `paths.iconName` 放置并在恢复时自动补齐） |
| `/etc/cron.d/xiaomi-plugin-hub-restore` 与 `/data/plugin/plugin-hub/boot-restore.sh` | 开机自动恢复入口与脚本 |

> **撤下边界说明**：以下命令**仅用于撤下 Hub 原生入口、`native-projections.json` 投影列表及相关接入资源，不等同于完整卸载本项目或卸载全部业务插件**，也不会清理全部认证材料或删除全部运行数据。各受管插件状态文件（`state/<id>.json`）中保存的 `nativeProjected` 固定状态会一并保留；当设备仍存在受管插件安装状态记录时，`/etc/systemd/system/xiaomi-plugin-hub-restore.service` 将被保留，且后续通过 `sh scripts/deploy.sh install|upgrade|repair` 重装 Hub 入口时（内部调用 `native_entry.install()`）会自动从既有受管状态重新同步 `native-projections.json`（并补齐缺失图标），无需等待下次开机恢复；完整卸载、数据保留与配置清理遵循独立的生命周期契约（见 [部署与回退计划](DEPLOYMENT.md) 与 [项目路线图](ROADMAP.md)）。

撤下操作仅作用于本项目专属接入资源，不回写或改写任何官方 `.list` 文件：

```sh
systemctl disable --now xiaomi-plugin-hub.service
cd /data/plugin/plugin-hub/current
python3 -m hub.native_entry --withdraw
systemctl daemon-reload
nginx -t && systemctl reload nginx
```

## 4. 关键验证方法

变更原生入口读取扩展、Nginx 路由或桥接逻辑时，按以下要点验证：

- **离线与固件 Lua 回归**：运行 Python 单元/集成测试（[`tests/test_native_entry.py`](../tests/test_native_entry.py) 等）与 [`tests/native_entry_firmware.lua`](../tests/native_entry_firmware.lua)，验证四种 `DEV_TYPE` 下的列表/详情/筛选、桌面两表拼接不重复、`xmhub_<id>` 按需投影、未投影返回 `404`、`native-projections.json` 缺失或损坏时安全降级、家人账号隔离、伪造账号头拒止、CSRF 与官方更新委托。
- **实机验证要点（P1-B `xmhub_<id>` 尚待 RP05 实机验收）**：核验未认证 HTTPS 请求由固件返回 `400`；家人账号列表不可见且携带伪造头手动访问返回 `403`；执行正常官方目录刷新后，官方用户列表与服务端列表保留原有官方键且无第三方注入，同时所有者 `pluginhub` 与已固定 `xmhub_<id>` 原生入口可在桌面 `micro-app` 与手机 WebView 正常打开且保留隔离。
