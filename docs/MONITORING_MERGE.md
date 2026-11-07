# 设备管家与 sysmon 合并设计（Issue #7）

状态：已确定新安装契约（无历史兼容负担，按单一监控插件实施）。

## 1. 唯一身份与落点

合并后标准目录仅保留一款系统监控插件，移除 `sysmon` 独立构建项、适配器与专属服务，标准插件目录由 9 款收敛为 8 款：

- **插件键 / UI key**：`devicemanager`
- **显示名称**：设备管家
- **版本号**：`1.0.0-hub.1`
- **数字 ID**：`11001`
- **回环监听**：`127.0.0.1:18080`
- **程序发布目录**：`/data/plugin/xiaomi-device-manager`（版本目录 `releases/<ver>-<op>`，活动软链 `current`）
- **持久状态目录**（位于 `releases/` 与 systemd `RuntimeDirectory` 之外，程序升级、重装、服务重启与卸载均保留）：`/data/plugin/xiaomi-device-manager/state`
  - 历史趋势文件：`/data/plugin/xiaomi-device-manager/state/history.json`（每 60 秒追加 1 点，上限 1440 点）
  - 本地策略配置：`/data/plugin/xiaomi-device-manager/state/config.json`（`{"upsAutoShutdown": false}`，全新安装默认关闭）
  - UPS 计时状态：`/data/plugin/xiaomi-device-manager/state/ups-timer.json`（记录 `boot_id`、`started_boottime`、`started_at`）
  - 会话签名密钥：`/data/plugin/xiaomi-device-manager/state/session.key`（权限 `0600`）
- **systemd 服务**：`xiaomi-device-manager.service`
- **Nginx 路由配置**：`xiaomi-device-manager.conf`
- **本仓库自研源码目录**：[`adapters/devicemanager/`](../adapters/devicemanager/)
  - 清单规格：[`adapters/devicemanager/spec.json`](../adapters/devicemanager/spec.json)
  - 统一后端：`adapters/devicemanager/runtime/server.py`
  - 单一仪表盘前端：`adapters/devicemanager/ui/{index.html,styles.css,app.js}`
  - 图标与配置模板：`adapters/devicemanager/assets/devicemanager.png`、`adapters/devicemanager/xiaomi-device-manager.service`、`adapters/devicemanager/xiaomi-device-manager.conf`

不保留旧 `/api/info`、端口 `9301`、`sysmon` 别名或历史数据迁移器。

## 2. 功能取舍与缓存策略

| 能力模块 | 合并实现方案 | 刷新与缓存策略 | 缺失/异常处理 |
| --- | --- | --- | --- |
| CPU、内存、容量、负载 | 后台共享采样器维护最新快照，分离原始数值（Bytes / 百分比 / Load）与前端格式化；CPU 优先按 `/proc/stat` 差值计算，不可用时回退至 `/proc/loadavg` 并标注 `source` | 共享快照约 1~2 秒更新；前端可见时每 2 秒拉取 `/api/live`，不触发逐请求阻塞采样 | 读取失败字段返回 `null` 与 `source: "unavailable"`，不伪装为 `0%` |
| 网络与磁盘 I/O | 网络仅汇总 `/sys/class/net` 中 `operstate == "up"` 的非虚拟物理网卡（排除 `lo` 与 `/virtual/`）；磁盘仅汇总 `/proc/diskstats` 中 `sd[a-z]+`、`nvme\d+n\d+` 整盘 | 随共享实时采样按单调时钟差值计算 `rxBps`/`txBps` 与 `readBps`/`writeBps`（单位 `B/s`） | 无活动设备或计数器不可读时速率返回 `null`，明确标注设备列表 |
| 温度与风扇 | 枚举 `/sys/class/hwmon`（含标签、`drivetemp`）与 `/sys/class/thermal` 温度明细，以及 `hwmon` 下 `fan*_input` 转速（RPM） | 随 `/api/live` 返回；概览最高温明确返回 `sensorLabel`、`sensorSource` 与 `chip`，不把非 CPU 传感器统称为 CPU 温度 | 无传感器时 `available: false`、列表为空，页面如实展示“未检测到传感器” |
| 硬盘健康（SMART） | 枚举物理磁盘并调用 `smartctl -n standby,0 -H -A -i -j /dev/<name>`，解析型号、序列号、容量、温度、SMART 状态、通电小时及关键属性（5/197/198/199） | 内存缓存 300 秒（5 分钟）；休眠盘不主动唤醒并标记 `standby: true`；只读不提供自检/修复/唤醒操作 | `lsblk` 或 `smartctl` 不可用时返回 `available: false`，单盘休眠或不支持 SMART 独立标注 |
| Docker 容器与资源 | 以 `docker ps -a --format "{{json .}}"` 全量容器列表为基础，汇总 `running`/`exited`/`other` 计数；仅对运行中容器合并 `docker stats --no-stream` 资源指标 | `docker stats` 结果缓存 10 秒；`miot_central` 固定标记 `system: true`；只读不提供容器启停/删除 | 停止容器 `stats` 固定为 `null`，不伪造 `0%`；Docker 不可用时返回 `available: false` 与原因摘要 |
| 历史趋势 | 后台独立采样线程复用共享快照，每 60 秒向 `state/history.json` 原子写入 1 个采样点，保留最近 1440 点（约 24 小时），支持服务重启后重读 | 60 秒后台落盘，随 `/api/details` 返回 | 历史为空时返回 `points: []`，前端如实提示等待采样，不生成假曲线 |
| UPS 监控与保护 | 读取固件 UCI `system.ups.state` 与 `system.ups.health`；独立后台线程每秒检查，按开机单调时钟（`CLOCK_BOOTTIME`）与 `boot_id` 计时 | 全新安装自动关机策略默认关闭（`policyEnabled: false`）；启用后连续 `UPS` 满 300 秒再次确认仍为 `UPS` 后调用可注入关机执行器，失败重试节流 30 秒 | 恢复 `ADAPTER`、读取失败/未知（`None`）或关闭策略时立即重置计时；同次 boot 重启保留计时，跨 boot 自动丢弃旧计时 |

## 3. 同源路由、认证与 HTTP API 契约

### 3.1 认证与路由边界

1. 生产管理入口绑定经过权限隔离的 Unix Socket `/run/xiaomi-device-manager/http.sock`（专用运行目录 `0750`、Socket 权限 `0660`，属组为可信反代组 `www-data`），仅允许可信代理连接并提交认证头；回环端口 `127.0.0.1:18080` 仅保留匿名 `/healthz` 健康检查，不接受管理会话签发或接口调用。
2. `xiaomi-device-manager.conf` 将 `/plugin/u?<uid>/devicemanager/` 下的页面、静态资源与全部 `/api/*` 请求同源反代至 `http://unix:/run/xiaomi-device-manager/http.sock`，并传递 `X-Xiaomi-Client-Verify`、`X-Xiaomi-Client-DN` 与 `X-Real-IP`。
3. 客户端访问页面入口 `/` 或 `/index.html` 时，必须通过可信代理转发的目标管理员客户端证书校验（`X-Xiaomi-Client-Verify=SUCCESS` 且 `X-Xiaomi-Client-DN` 匹配目标管理员用户），不接受无证书身份或仅凭回环 IP 的请求；校验通过后服务端签发 HMAC 会话 Cookie `xiaomi_devicemanager_session`（`HttpOnly; SameSite=Strict`）并向页面注入会话令牌与 CSRF 令牌。
4. 除 `/healthz` 外，所有 `/api/*` 接口均校验有效会话（Cookie 或 `X-DeviceManager-Session` 头），未授权访问返回 `401 Unauthorized`；`POST /api/ups/policy` 额外校验 `X-CSRF-Token`，缺失或错误返回 `403 Forbidden`。HTTP API 不提供任何直接关机或命令执行接口。

### 3.2 接口定义

- **`GET /healthz`**（无敏感信息，供安装器就绪探活）：
  - 返回 `200 {"ok": true, "service": "xiaomi-device-manager", "version": "1.0.0-hub.1"}`
- **`GET /api/live`**（轻量实时快照，可见页面每 2 秒轮询）：
  - 返回 `sampledAtMs`、`updatedAt`、`hostname`、`platform`、`kernel`、`uptimeSec`、`cpu`（`percent`、`source`、`cores`、`load`）、`memory`（`percent`、`totalBytes`、`usedBytes`、`availableBytes`、`source`）、`storage`（`mount`、`percent`、`totalBytes`、`usedBytes`、`freeBytes`、`source`）、`network`（`interfaces`、`rxBps`、`txBps`、`unit: "B/s"`、`source`）、`diskIo`（`devices`、`readBps`、`writeBps`、`unit: "B/s"`、`source`）、`sensors`（`available`、`summary`、`temperatures`、`fans`）、`ups`（`available`、`state`、`health`、`policyEnabled`、`shutdownAfterSec`、`timer`）。
- **`GET /api/details`**（慢速详情与历史曲线，页面加载、切换可见性或手动刷新时拉取，可见时每 15 秒低频更新）：
  - 返回 `sampledAtMs`、`drives`（`available`、`cachedAtMs`、`ttlSec: 300`、`standbyProtected: true`、`items`）、`docker`（`available`、`cachedAtMs`、`statsTtlSec: 10`、`serviceActive`、`version`、`error`、`counts`、`containers`）、`history`（`intervalSec: 60`、`maxPoints: 1440`、`points`）。
- **`POST /api/ups/policy`**（本地策略最小开关，需会话 + `X-CSRF-Token`）：
  - 请求体：`{"enabled": true | false}`
  - 持久化更新 `/data/plugin/xiaomi-device-manager/state/config.json` 中的 `upsAutoShutdown`，当设为 `false` 时立即清除活动关机倒计时，返回 `200 {"ok": true, "ups": ...}`。

## 4. 页面分区与前端轮询规则

单一仪表盘页面（`adapters/devicemanager/ui/`）适配桌面与窄屏，包含五个清晰分区：

1. **实时总览区**：主机与运行时间、CPU 占用与来源/负载、内存用量、存储池容量、活动物理网卡上下行速率、物理磁盘读写速率、最高温度（明确显示具体传感器名称与来源）。
2. **UPS 电源与自动关机保护区**：固件供电状态（适配器 / UPS 后备 / 不可用）、健康标志、自动关机策略开关状态（默认关闭，支持同源 CSRF 切换）及 300 秒倒计时状态。
3. **24 小时历史趋势区**：展示 CPU、内存、存储、温度、网络吞吐与磁盘 I/O 历史曲线；无采样点时明确提示“暂无历史采样点”，不绘制假曲线。
4. **硬盘健康（SMART）区**：展示每块物理硬盘型号、序列号、容量、待机保护状态（休眠盘不唤醒）、温度、SMART 健康、通电小时与关键错误计数。
5. **传感器/风扇与 Docker 容器区**：展示全部 hwmon/thermal 温度与风扇 RPM 明细；展示 Docker 服务状态、运行/退出容器计数及容器列表（运行中容器显示实时资源占用，停止容器显示状态且不伪造资源指标，`miot_central` 标注系统容器）。

前端轮询规则：
- 通过正则从 `window.location.pathname` 提取 `/plugin/<uid>/<plugin>` 前缀构造同源 API URL，兼容浏览器与桌面客户端带盘符路径（如 `/D:/plugin/...`）。
- 监听 `document.addEventListener("visibilitychange", ...)`：`document.hidden === true` 时暂停定时器；恢复可见时立即刷新 `/api/live` 与 `/api/details`。
