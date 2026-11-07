# 单一原生市场入口

2026-11-08：RP05 固件 1.0.9.464 已通过本轮单入口验收。官方目录刷新后，所有者可以从小米客户端在移动网络下立即打开“社区插件市场”。本轮没有部署子插件，也没有重启设备。

后续旧前端功能修复已将设备管家纳入市场内部导航，并修复 PNG 图标、桌面 API 路径及两列表重复分类，当前进展见 [旧前端客户端验收](LEGACY_CLIENT_ACCEPTANCE.md)。下文验收记录保留单入口首批的范围。

## 实现与身份边界

固件的 `luci.function.NasPluginCenter` 用 `plugincenter -u <user> list` 生成市场列表和应用列表，用 `plugincenter -u <user> -p <plugin> info` 查询详情。固件原有 CGI 在调用这些函数前完成证书或令牌认证，设置 `USER`、`MIUID` 等环境变量。

本项目通过独立 Nginx 配置把 `plugin_list`、`plugin_control`、`get_app_list`、`get_open_history` 四个精确地址交给 [native-api.cgi](../adapters/hub-store/native-api.cgi)，继续使用原有 LuCI dispatcher 和认证。独立的 [读取扩展](../adapters/hub-store/native-read.lua) 只在所有者请求中组合 `pluginhub`：

- 列表保留官方命令的原始结果，并加入一个市场描述；原有 system/install/upgrade 筛选及客户端 URL 转换继续由固件完成。
- `pluginhub` 的 `info` 从同一描述生成，页面使用 `/index.html#/`；配套 `config` 与 `frontend` 一致。
- 家人账号沿用官方结果；所有者也必须在本项目白名单中。
- 官方目录刷新、官方应用安装、升级、卸载继续委托原处理程序。社区市场自身不提供固件卸载按钮，生命周期由本项目管理。

`pluginhub` 不写入任何用户 `.list` 或共享 `server.list`，因此官方目录对账没有可删除的社区注册记录。实现不修改固件 Lua 文件，不替换固件公钥，不改 `/etc/config/plugin`，也不依赖定时恢复共享缓存。

市场页面走 [native-page.cgi](../adapters/hub-store/native-page.cgi)。FCGI 使用与官方 API 一致的 `NAS_AUTH_METHOD=3` 完成认证；[Python 桥接](../hub/native_entry.py) 从认证后的 `USER` 读取账号，逐次检查白名单，随后通过 Unix socket 转发。它不采用客户端传入的账号头。市场后端开启 `--native-access-file` 后再次检查认证账号；现有市场会话与 CSRF 验证继续保留。

白名单保存在设备 `/data/plugin/plugin-hub/native-access.json`，权限 `0600`，初始只包含所有者。`user_id` 是市场的所有者，`allowed_users` 是允许访问的 NAS 账号列表。新增白名单账号不会自动向该账号显示原生入口；配置变更后应重启本项目市场服务，使后端加载相同名单。实际账号值不写入仓库。

## 部署资源与撤下

[安装入口](../hub/native_entry.py) 接受 `--user-id`、`--catalog`，也支持 `--root` 隔离验证。它写入以下项目资源；服务启动和 Nginx 重载须在配置检查通过后执行。

| 资源 | 用途 |
| --- | --- |
| `/data/plugin/plugin-hub/current/` | 本项目运行代码、Web 页面和 CGI |
| `/data/plugin/plugin-hub/catalog/` | 经验证的公开签名目录，不含签名私钥 |
| `/data/plugin/plugin-hub/native-entry.json` | 唯一原生市场描述 |
| `/data/plugin/plugin-hub/native-access.json` | 项目账号白名单 |
| `/data/plugin/plugin-hub/admin-token` | 本项目市场会话签名材料 |
| `/etc/systemd/system/xiaomi-plugin-hub.service` | 市场服务 |
| `/etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf` | 四个 API 精确地址及本项目页面路由 |
| `/data/plugin/www/icon/pluginhub.icon` | PNG 图标；旧 SVG 在后续兼容修复中替换 |

撤下步骤只作用于本项目资源，保留目录、持久化状态和备份，不回写任何旧用户列表：

```sh
systemctl disable --now xiaomi-plugin-hub.service
cd /data/plugin/plugin-hub/current
python3 -m hub.native_entry --withdraw
systemctl daemon-reload
nginx -t && systemctl reload nginx
```

## 本轮验证证据

- 本地新增 4 项测试：单入口描述/安装/撤下保持三份固件列表不变；家人携带所有者会话及伪造账号头仍被拒绝；转发认证账号及 CSRF；后端再次校验白名单，旧直连代理路径不信任新增账号头。
- 既有 5 项 Web 服务认证、CSRF、安装/卸载与交付回归通过；合计 9 项通过。
- [固件侧 Lua 验收](../tests/native_entry_firmware.lua) 使用 NAS 自带的官方处理函数，验证列表、详情、应用导航、筛选、账号隔离及官方更新委托，结果通过。
- 本轮公开签名目录校验通过：1 个设备管家候选包、7 项校验和。该包供市场展示，本轮未安装。
- 设备 HTTPS → Nginx → FCGI → 市场 Unix socket：所有者列表、详情、应用列表均成功；页面和带市场会话的目录接口均为 HTTP 200。家人列表没有市场入口，手动访问并伪造账号头返回 403；无认证访问由固件返回 400。
- 正常官方目录刷新返回业务码 0，紧接着的列表、详情、页面和目录接口全部成功，没有定时恢复等待窗口。
- 部署时所有固件列表 SHA-256 均不变。首次正常目录刷新改写了所有者列表和共享缓存；当时未保存逐字段差异，不能宣称它们与部署前逐字节一致。第二次刷新前后，所有者、家人及服务端三份列表均逐字段、逐字节一致，官方键完整保留，均无 `pluginhub`。家人列表在本轮刷新检查中一直未变。
- 所有者已确认：手机关闭 Wi-Fi、完整重开小米客户端，在官方市场刷新后成功打开社区插件市场。
- 收尾时 Nginx、Docker、社区市场为 active；设备管家为 inactive。

设备内验收会话通过固件 `NasAuth` 创建，令牌未导出；仅清理本轮新建会话，保留已有会话。部署基线留在设备本项目的 `backups/native-entry-*` 下，不提交账户、地址或连接材料。

本轮证明单入口在该固件与实际远程客户端路径可用。重启及 OTA 尚未验证；子插件仅按社区市场托管状态导航、避免再次登记进官方用户列表的改造留待下一批。
