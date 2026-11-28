# 设备管家（`devicemanager`）插件设计契约

本文件定义第一方系统监控插件 **设备管家（`devicemanager`）** 的持久化边界、采样语义、UPS 保护策略与接口职责。具体实现与完整字段结构以 `adapters/devicemanager/runtime/server.py` 与 `adapters/devicemanager/spec.json` 为准；通用安全与平台约束见 `docs/SECURITY_ARCHITECTURE.md` 与 `docs/RUNTIME_CONSTRAINTS.md`。

## 1. 插件身份与持久化边界

- **插件标识**：键/UI key `devicemanager`、数字 ID `11001`、健康探活回环端口 `127.0.0.1:18080`（版本号以 `spec.json` 为准）。
- **目录分离**：
  - 程序版本目录：`/data/plugin/xiaomi-device-manager/releases/` 与 `current` 软链（随升级替换与卸载移除）。
  - 持久状态目录：`/data/plugin/xiaomi-device-manager/state/`（位于 `releases/` 与 systemd `RuntimeDirectory` 之外，升级、重装、重启与默认卸载均保留），保存 24 小时历史趋势（`history.json`）、本地策略配置（`config.json`）、UPS 断电计时状态（`ups-timer.json`）与会话签名密钥（`session.key`，权限 `0600`）。

## 2. 采样语义与硬件保护契约

- **如实表达不可用状态**：CPU、内存、存储、网络/磁盘 I/O、传感器、硬盘与 Docker 任一项读取失败或设备不适用时，必须返回明确不可用标记或 `null`，**严禁伪装为 `0%` 或生成假曲线**。
- **实时与慢速分层采样**：
  - 实时遥测（CPU、内存、存储、活动物理网卡与物理整盘单调时钟差分速率、温度/风扇明细及 UPS 状态）由后台共享采样器周期维护，避免逐请求阻塞采样；最高温必须附带实际传感器来源标识，不将非 CPU 传感器统称为 CPU 温度。
  - **硬盘健康（SMART）休眠保护**：采用长周期缓存（5 分钟），只读查询且**严禁主动唤醒处于休眠态（`standby`）的机械硬盘**；不提供自检、修复或唤醒操作。
  - **Docker 容器只读统计**：对容器列表与运行中容器资源统计采用短周期缓存（10 秒，失败响应不缓存）；停止容器的资源统计固定为空值，不伪造 `0%`；`miot_central` 固定标注为系统核心容器；本插件仅做只读观测，不提供启停/删除操作。
  - **24 小时历史趋势**：每分钟后台落盘 1 个采样点，滚动保留最近 1440 点，服务重启后可续读。

## 3. UPS 断电自动关机策略与生命周期

### RP05 的供电来源、UPS 健康与原厂存储保护

在 RP05 固件 `1.0.9.464` 上，原厂 `/usr/sbin/ups` 接到供电切换信号后写入 `system.ups.state`。切到 `UPS` 时调用 `power sleep` 保护数据池和磁盘，切回 `ADAPTER` 时调用 `power wake`。两者由固件直接处理。原厂 `/system/get_device_status` 将供电状态折叠为外接 UPS 是否启用，并单独返回健康状态。设备管家读取原始 UCI 字段以显示供电来源。

原厂电源钩子 `/etc/syshotplug/power/01.pre` 在 `sleep` 和 `reboot` 分支均调用 `xqled sys_shutdown` 设置灯效，`99.post` 在这两个分支处理 SATA。仅凭灯效无法判定整机是否关机。在一次短时断电实测中，固件约 23 秒后进入存储保护，Linux 和设备管家继续响应。恢复市电后，内核启动时间未变。见[该次断电记录](../../docs/evidence/pr53-ups/ups-capture-dm9.jsonl)。

同一固件的 `do_unhealth` 分支把 `system.ups.health` 更新为 `UNHEALTH`，并同步内存状态 `UPS_HEALTH`。该分支只报告外接 UPS 健康异常。持续断电时原厂是否还会请求整机关机、UPS 何时会停止输出，现有短测均未验证。

| 界面项目 | 数据及含义 |
| --- | --- |
| NAS 供电来源 | `system.ups.state=ADAPTER` 表示适配器供电，`UPS` 表示电池供电。`DISABLE`、缺失或未识别时显示未知。 |
| 外接 UPS 连接 | 接口字段 `connected` 由固件状态生成。识别到 `ADAPTER` 或 `UPS` 时为已连接，`DISABLE` 为未连接，缺失或未识别为未知。 |
| 外接 UPS 健康 | `system.ups.health` 单独报告 `HEALTH` 或 `UNHEALTH`。固件初始化时也可能写入 `HEALTH`，只有连接已确认时才显示健康正常。明确断开时显示不适用。 |
| NAS 工作模式 | `system.device.power` 通过 `devicePower` 返回。`wake` 表示唤醒模式，`sleep` 表示原厂存储休眠保护模式，读取失败或其他值显示未知。 |

### 在 Windows 官方客户端查看断电倒计时

原厂 Windows 客户端在进入存储保护时可能返回 HTTP 200 的原厂业务错误，随后拒绝请求（HTTP 400）。设备管家只接受带有自身成功标志的采样。所有读取通道中断后，界面保留最后一条样本的时间、供电、策略及当时的剩余秒数，标记为非实时。首次打开且尚无样本时显示未知。

1. 使这台 Windows 信任局域网 Hub 的 HTTPS 服务器证书，并确认能用相同的主机名或 IP 打开 Hub。使用自签证书时，先从机主的 SSH 连接核对 `/data/plugin/plugin-hub/tls/lan-cert.pem` 的 SHA-256 指纹。
2. 在 Windows 官方客户端打开设备管家，展开「Windows 断电监测连接」，复制本机配对码。
3. 在浏览器中以机主身份登录局域网 Hub，进入设备管家的「Windows 断电监测授权」，粘贴配对码并授权。重新打开 Windows 设备管家，确认连接显示已连接。此后在同一窗口查看市电、电池及后台剩余秒数即可。

授权绑定一台客户端。Windows 本机保存公开配对标识；正常登录的官方窗口以此领取 15 分钟有效的只读票据，票据只保存在页面内存中。独立局域网入口只返回 UPS 样本。绑定另一台客户端或撤销授权，会使上一份授权签发的票据失效。Windows 仍需能直接连通该 NAS 的局域网 HTTPS 地址。

### 设备管家关机策略

- 全新安装默认关闭插件关机策略（`upsAutoShutdown: false`）。原厂存储保护可在插件倒计时结束前触发。
- 机主开启策略后，设备管家从首次采到 `UPS` 开始计时。倒计时只表示距离插件复核的时间。连续满 300 秒时，插件重新读取供电来源，并复核策略仍已开启，才向系统请求关机。只有新的 UPS 样本才能推进剩余秒数。
- 到期后，界面收起进度条。发送期间显示「插件正在请求系统关机」。系统接受后显示「插件已请求系统关机」，本轮断电不再重复请求。此时恢复市电或关闭插件策略均无法撤销已经发给系统的请求。整机何时断电仍取决于系统。请求失败和结果未确认分别显示，只有策略仍开启且持续电池供电时，插件才按 30 秒重试间隔再次复核。复电或关闭策略会清除插件本轮记录。
- 原厂存储休眠在面板标题中单独标出，恢复市电后仍可能持续到固件唤醒存储。采样中断时保留最后采样时间和当时的计时或请求结果，停止显示实时进度。单凭失联无法区分 NAS 关机、网络中断或采样服务停止。
- 恢复适配器供电、供电状态未知或关闭策略都会中止尚在进行的倒计时。如果系统已经接受关机请求，短暂读不到供电状态时保留该结果，避免同一轮电池供电重复请求。计时基于 `CLOCK_BOOTTIME` 和内核 `boot_id`，同一次开机内插件重启可续计，主机重启后旧计时失效。

## 4. 通信、认证与接口职责

- **通信与隔离**：生产管理请求经独立 Unix Socket（`/run/xiaomi-device-manager/http.sock`）接入；回环 TCP 端口 `127.0.0.1:18080` 仅开放匿名 `GET /healthz` 探活（`health_only=True`）。
- **认证与防乱序**：工作台业务接口校验设备管家会话，写操作另校验 `X-CSRF-Token` 和请求来源。独立 LAN 路径 `GET /api/ups-monitor/sample` 单独验证专用只读票据，仅返回 UPS 采样时间、状态和计时。健康探测使用 `/healthz`。
- **主要端点**（完整请求/响应字段见 `adapters/devicemanager/runtime/server.py`）：
  - `GET /healthz`：无敏感信息探活。
  - `GET /api/live`：轻量实时遥测快照（前端可见时高频轮询）。
  - `GET /api/details`：慢速详情（SMART、Docker 统计与 24 小时历史趋势）。
  - `POST /api/ups/policy`：切换并持久化 `upsAutoShutdown`（支持 `enabled` 及用于跨请求防乱序的 `clientSeq` / `clientId` 参数）；关闭策略时立即清除活动倒计时。
- **前端轮询约定**：`/api/live` 与 `/api/details` 分别按通道递增请求序号丢弃乱序旧响应，不以墙上时钟 `sampledAtMs` 过滤；页面不可见（`document.hidden`）时暂停轮询，恢复可见时立即刷新。
