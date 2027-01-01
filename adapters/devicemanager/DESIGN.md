# 设备管家（`devicemanager`）插件设计契约

本文件定义第一方系统监控插件 **设备管家（`devicemanager`）** 的持久化目录、采样策略、UPS 断电保护逻辑与接口职责。具体字段和实现以 `adapters/devicemanager/runtime/server.py` 与 `adapters/devicemanager/spec.json` 为准，全仓安全与固件约束见 [`../../docs/SECURITY_ARCHITECTURE.md`](../../docs/SECURITY_ARCHITECTURE.md) 与 [`../../docs/RUNTIME_CONSTRAINTS.md`](../../docs/RUNTIME_CONSTRAINTS.md)。

## 1. 插件标识与持久化分离

- **基本标识**：插件键 `devicemanager`、数值 ID `11001`、健康探活回环端口 `127.0.0.1:18080`（版本号以 `spec.json` 为准）。
- **目录分离**：
  - **程序目录**：`/data/plugin/xiaomi-device-manager/releases/` 与 `current` 软链（随升级替换或卸载清除）。
  - **持久状态目录**：`/data/plugin/xiaomi-device-manager/state/`（位于版本目录与 `RuntimeDirectory` 外，升级、重装、重启及默认卸载均保留），存放 24 小时历史趋势（`history.json`）、策略配置（`config.json`）、断电计时状态（`ups-timer.json`）、SMART 自检计划与历史（`smart-schedule.json`、`smart-history.json`）、硬件告警规则与冷却状态（`alert-rules.json`、`alert-state.json`）及会话密钥（`session.key`，权限 `0600`）。

## 2. 采样规则与硬件保护

- **不伪造假数据**：CPU、内存、磁盘/网络速率、传感器、硬盘 SMART 或 Docker 状态任一项获取失败或不适用时，返回明确的不可用标记或 `null`，**严禁伪装为 `0%` 或编造平稳曲线**。
- **快慢分层采样**：
  - **实时指标**：后台采样器按周期更新 CPU、内存、存储空间、物理网卡/整盘单调差分吞吐、温度/风扇及 UPS 状态，避免前端请求直接阻塞系统命令；最高温须附带实际传感器来源标识，不能把系统/硬盘传感器统标成 CPU 温度。
  - **硬盘健康（SMART）休眠保护与自检边界**：日常状态探测采用 5 分钟缓存且只读查询（`smartctl -n standby,0`），**绝不在后台采样中主动唤醒处于休眠态（`standby`）的机械硬盘**。仅在机主显式发起快速/扩展 SMART 自检或配置定时自检计划时执行 `smartctl -t short` / `smartctl -t long` / `smartctl -X`：对休眠盘发起手动自检前必须经机主二次确认唤醒（`confirmWake: true`）；定时自检默认开启「跳过休眠硬盘（`skipStandby`）」保护，休眠盘保持不唤醒；同一物理盘禁止并发启动自检，且不提供破坏性磁盘修复操作。
  - **后台硬件告警评估**：独立诊断工作线程按规则评估盘体温度、系统温度传感器、坏道扇区计数、SMART 整体健康及 `/nas/pool0` 存储占用，结合迟滞回差与冷却窗口去重，通过 Hub 通知中心与可选的非阻塞 HTTP/HTTPS Webhook 主动告警。
  - **Docker 容器观测**：采用 10 秒短缓存（异常结果不缓存），已停止容器资源统计固定返回空值而不填 `0%`；`miot_central` 固定标识为系统核心容器；本插件只做观测，容器操作交由 `dockerctl`。
  - **24 小时历史趋势**：后台每分钟记录 1 个点并滚动保留最多 `1440` 点，服务重启可接续读取。

## 3. UPS 供电观测、原厂存储保护与关机策略

### RP05 原厂供电状态与存储保护机制
在 RP05 固件 `1.0.9.464` 上，原厂 `/usr/sbin/ups` 收到电源切换事件后会写入 `system.ups.state`：切入 `UPS` 电池供电时由固件自动调 `power sleep` 进入存储休眠保护以护住数据池与磁盘，恢复 `ADAPTER` 市电时再调 `power wake`。需要注意，原厂自己的 `/system/get_device_status` 会把供电来源折叠成简单开关，所以设备管家直接读取底层 UCI 原字段来区分来源与工作模式。

此外，原厂钩子 `/etc/syshotplug/power/01.pre` 无论进 `sleep` 还是 `reboot` 都会调 `xqled sys_shutdown` 改变指示灯，而 `99.post` 在这两个分支都会操作 SATA，因此不能凭灯效判断是否真正关机。在 `1.0.9.464` 固件的短时物理断电实测中，固件约 `23` 秒后把存储带入 `sleep` 保护，此时 Linux 内核和设备管家仍继续运行，市电恢复后系统开机时间并没有重置。另查固件 `do_unhealth` 分支只负责把 `system.ups.health` 与内存状态标为 `UNHEALTH`（提示外接 UPS 健康异常）。**至于持续电池供电超过更长时间后原厂是否最终会触发整机关机，现有 5 分钟内复电的短测尚未覆盖**。

| 界面展示字段 | 数据来源与判定逻辑 |
| :--- | :--- |
| **NAS 供电来源** | 读取 `system.ups.state`：`ADAPTER` 显示适配器供电，`UPS` 显示电池供电，`DISABLE`、缺失或未识别显示未知 |
| **外接 UPS 连接** | 接口字段 `connected` 依据固件状态判断：`ADAPTER` 或 `UPS` 为已连接，`DISABLE` 为未连接，其余未知 |
| **外接 UPS 健康** | 读取 `system.ups.health`（`HEALTH` / `UNHEALTH`）；因固件初始化时也可能预写 `HEALTH`，**仅在确认已连接后才显示健康正常**，明确断开时显示不适用 |
| **NAS 工作模式** | 读取 `system.device.power`（接口字段 `devicePower`）：`wake` 为唤醒工作、`sleep` 为原厂存储休眠保护，其余显示未知 |

### Windows 官方客户端同窗断电监测
固件进入 `sleep` 存储保护期间，小米 Windows 官方客户端可能先通过原厂接口收到 HTTP 200 业务错误（如 `1019`、`1011`），随后 Nginx 转发开始直接返回 HTTP `400`。因此设备管家设计了一套独立只读通道，让 Windows 在配对一次后仍能在同一官方窗口里看到实时 UPS 读数与倒计时；若所有通道均失联，则停在最后一条样本的时间和状态并标明“非实时”（首次打开尚无历史样本时显示未知）。

1. 让该台 Windows 信任局域网 Hub（默认 `:18443`）的 HTTPS 证书，并确保能通过同一主机名或 IP 访问（使用自签证书时请先从 SSH 核对 `/data/plugin/plugin-hub/tls/lan-cert.pem` 的 SHA-256 指纹）。
2. 在小米 Windows 客户端中打开设备管家，展开「Windows 断电监测连接」，点「复制配对码」。若客户端限制写入剪贴板，按提示在已选中的文本框中按 `Ctrl+C`。
3. 在浏览器登录局域网 Hub，进入设备管家，展开「Windows 断电监测授权」。粘贴 32 位配对码并授权。更换电脑时，面板会显示当前授权的配对码，确认后旧电脑的只读授权即失效。
4. 首次授权后，在 Windows 客户端重新打开设备管家。面板收到有效 UPS 样本后会显示「已连接」，此时可在同一窗口查看供电状态和倒计时。暂时不需要监测时可点「暂停连接」，需要取消这台电脑的读数权限时在局域网页面点「撤销授权」。

每次授权绑定一台桌面客户端：Windows 本地仅存公开配对标识，由已登录的官方窗口凭该标识兑换 15 分钟有效的只读票据放在页面内存中；独立只读接口 `GET /api/ups-monitor/sample` 只允许拿这份票据查询 UPS 采样时间、供电与计时，不暴露任何其余系统或管理能力。改绑另一台电脑或网页端撤销授权时，旧票据立即作废。

### 设备管家自动关机策略
- 全新安装默认关闭（`upsAutoShutdown: false`）；即使插件策略开启，固件也往往会更早进入原厂存储保护。
- 开启策略并首次采到 `UPS` 供电后开始计时，倒计时仅代表「距离插件发起关机复核」的等待时间。只有当连续电池供电满 **`300` 秒**、且插件复核此刻供电仍为 `UPS` 且策略仍为开启时，才向系统提交关机请求（且只有新采到的 `UPS` 样本才能推进倒计时）。
- 倒计时到期后界面收起进度条：正在调用时显示「插件正在请求系统关机」，系统接收请求后改为「插件已请求系统关机」且同一轮电池供电不再重复提交（此时恢复市电或关闭策略已无法撤回系统已收下的关机请求，最终何时断电由系统决定）。若系统调用失败或返回未确认，界面分别提示并在策略开启且仍在电池供电期间按每 **`30` 秒**间隔重试。
- 只要恢复适配器供电、供电变成未知或用户关闭策略，尚在倒计时中的等待立即取消；若已经向系统成功交过请求，哪怕短暂读不到供电也会保留「已请求」状态防止同一轮重复下发。恢复市电或关闭策略会清空插件本轮状态。计时依赖内核 `CLOCK_BOOTTIME` 与 `boot_id`，同一轮开机内重启插件服务能继续计时，整机重启后旧计时自动失效。

## 4. 接口通信与鉴权职责

- **通信边界**：控制与监控请求统一经独立 Unix Socket（`/run/xiaomi-device-manager/http.sock`）进入；回环地址 `127.0.0.1:18080` 只暴露匿名 `GET /healthz` 探活（`health_only=True`）。
- **认证与防乱序**：工作台接口校验独立会话，写操作同时校验 `X-CSRF-Token` 与同源边界；只读通道 `GET /api/ups-monitor/sample` 单独校验同窗只读票据。
- **核心端点**（完整字段以 `adapters/devicemanager/runtime/server.py` 为准）：
  - `GET /healthz`：匿名无敏感信息探活。
  - `GET /api/live`：轻量实时遥测快照（页面可见时每 2 秒轮询）。
  - `GET /api/details`：慢速详情（SMART 缓存、Docker 容器统计、24h 历史趋势，15 秒轮询）。
  - `POST /api/ups/policy`：切换并落盘 `upsAutoShutdown`（接收 `enabled` 及用于防并发乱序的 `clientSeq` / `clientId`）；关闭策略会立即清除进行中的倒计时。
- **前端轮询规则**：`/api/live` 与 `/api/details` 按各自通道递增请求序号丢弃旧回包，不用墙上时钟 `sampledAtMs` 过滤；当 `document.hidden` 为真时停止轮询，回到前台立即触发一次刷新。
