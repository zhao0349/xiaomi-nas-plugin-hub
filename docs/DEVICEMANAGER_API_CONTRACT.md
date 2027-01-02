# 设备管家后端与 API

设备管家（`devicemanager`）提供 NAS 实时遥测、硬盘与 Docker 状态观测，以及 UPS 供电监测和自动关机策略。前端通常先拉取轻量的实时快照，再按各自周期加载 SMART、容器统计与 24 小时历史趋势；修改 UPS 关机策略与授权 Windows 同窗只读监测属于两条彼此独立的操作。

## 入口与认证

前端从工作台 HTML 读取 `plugin-base-path`、`session-token` 和 `csrf-token`：局域网入口通常为 `/apps/devicemanager`，小米客户端则经社区市场或固定入口进入。下表路径均拼接在该前缀之后（仅跨页面只读采样接口使用独立地址）。工作台请求须携带 `X-DeviceManager-Session` 或 `xiaomi_devicemanager_session` Cookie，写请求须通过同源检查、以 JSON 对象提交并携带有效的 `X-CSRF-Token`；配对状态与监控票据只向各自指定的入口开放。

## 插件工作台接口

| 方法与路径 | 输入 | 成功响应与行为 |
| --- | --- | --- |
| GET `/healthz` | 无 | `ok, service, version`。可匿名探活 |
| GET `/api/live` | 无 | `ok, sampledAtMs, updatedAt, hostname, platform, kernel, uptimeSec, cpu, memory, storage, network, diskIo, sensors, ups, alertSummary, smartTestSummary` |
| GET `/api/details` | 可选查询 `historyCursor`（服务端返回的 `history.cursor` 不透明游标） | `ok, sampledAtMs, drives, docker, history, smartTests, alerts`。慢速数据有各自的缓存时间；省略 `historyCursor` 时返回完整历史，传入时仅在能确认旧样本未变更且连续续接时增量返回，否则回退完整历史 |
| GET `/api/ups/watch` | 可选查询 `mode=ADAPTER`、`UPS`、`DISABLE` 或 `UNKNOWN` | `ok, sampledAtMs, ups`。首次省略立即返回。传入上次模式时，供电变化、关机请求状态变化、电池供电新样本，或等待约 15 秒后返回 |
| POST `/api/ups/policy` | `{enabled: boolean, clientSeq?, clientId?}` | `{ok:true, applied:true, ups}`。同一客户端提交的序号小于或等于已接收值时返回 409，响应带最新 `ups` 与 `applied:false` |
| POST `/api/smart/test` | `{device, action: "short"\|"long"\|"abort", confirmWake?}` | 启动或中止指定物理盘 SMART 自检，返回 `{ok:true, smartTests}`。目标盘处于休眠态或电源状态未知且未传 `confirmWake:true` 时返回 409 `STANDBY_CONFIRM_REQUIRED`（含 `powerState: "standby"\|"unknown"`） |
| POST `/api/smart/schedule` | `{quick, extended, skipStandby, devices?}` | 更新并持久化定时 SMART 自检计划，返回 `{ok:true, schedule}` |
| POST `/api/alerts/rules` | `{cooldownSec, webhook, rules}` | 更新并持久化硬件告警规则与可选 HTTP/HTTPS Webhook，返回 `{ok:true, alerts}` |
| GET `/api/ups/pairing` | 从已登录的 LAN 管理面板调用 | `{ok:true, paired:false}` 或 `{ok:true, paired:true, origin, clientId}` |
| POST `/api/ups/pairing` | LAN 面板提交 `{"action":"authorize","clientId":"<配对标识>"}` 或 `{"action":"revoke"}` | 返回更新后的配对状态。授权绑定当前客户端，改绑或撤销会使旧只读票据失效 |
| GET `/api/ups/monitor-ticket` | 官方客户端入口，查询 `clientId` | 已配对时返回 `ok, origin, key, expiresAt`。`expiresAt` 为 Unix 秒，票据有效期 15 分钟 |

策略请求体最大 2048 字节。`enabled` 必须为布尔值，`clientSeq` 为正整数，`clientId` 最长 128 个字符。前端可为同一页面实例分配稳定 ID 并逐次递增序号。UPS 配对使用另一种标识，由 Windows 工作台生成 32 位小写十六进制串，供机主在 LAN 面板确认。

## 快照字段

| 对象 | 字段、单位与读取方式 |
| --- | --- |
| 实时快照 | `sampledAtMs` 为 Unix 毫秒，`updatedAt` 为 NAS 本地时分秒，`uptimeSec` 为系统运行秒数。近期快照可复用，比较新旧时分别处理实时与详情请求 |
| `cpu, memory` | CPU 含 `percent, cores, source, load.{load1,load5,load15}`。首次采样等情况下可按负载估算，见 `source`。内存含 `available, percent, totalBytes, usedBytes, availBytes, availableBytes, cachedBytes, swapTotalBytes, swapUsedBytes, swapPercent, source` |
| `storage, network, diskIo` | 存储含 `mount, percent, totalBytes, usedBytes, freeBytes, source`。网络含 `interfaces, rxBps, txBps`，磁盘含 `devices, readBps, writeBps`，两者的 `unit` 均为 `B/s`，并标注 `source` |
| `sensors` | `available, summary, temperatures[], fans[]`。温度条目给出 `chip, label, source, celsius`。`summary.maxCelsius` 对应可用传感器的最高温，可依 `sensorLabel, sensorSource, chip` 确认来源。风扇条目给出 `id, label, chip, source, rpm`，`summary.fanCount` 为读到转速的通道数 |
| `drives` | `available, cachedAtMs, ttlSec, standbyProtected, items[]`。每盘有 `device, model, serial, capacityBytes, rotationRate, standby, smartAvailable, smartPassed, temperatureCelsius, powerOnHours` 及重映射、待处理、不可校正扇区和 CRC 错误计数。SMART 默认缓存 300 秒；待机盘允许健康读数为空 |
| `docker` | `available, serviceActive, version, error, cachedAtMs, statsTtlSec, counts, containers[]`。计数分 `total/running/exited/other`。每个容器有 `id, name, image, state, status, ports, runningFor, system, stats`。统计默认缓存 10 秒，`stats` 可为 `null`，可用时含 `cpuPercent, memoryPercent, memoryUsage, networkIo, blockIo, pids` |
| `history` | `intervalSec, maxPoints, cursor, points[]`，传入 `historyCursor` 时附带 `incremental`（布尔值）。默认每 60 秒保存一个点，最多 1440 点。`cursor` 由当前服务实例标识与单调序号组成；仅当 `historyCursor` 对应同实例且该位置样本仍存在且内容未变更时，返回其后连续追加的新增点并标记 `incremental: true`；遇到服务重启、54 秒窗口内末点替换、同毫秒指标改写、时钟回拨、历史清空或游标点已被淘汰时，返回完整列表并标记 `incremental: false`。每点含 `at`（Unix 毫秒）、`cpuPercent, memoryPercent, storagePercent, storageUsedBytes, maxTempCelsius, maxFanRpm, networkBps, diskIoBps`。后两项分别是收发、读写合计的字节速率；任一分量缺失时，对应合计为 `null` |

风扇转速优先采自 `hwmon`。没有有效的 hwmon 转速时，设备管家读取 RP05 原厂 `mifan rpm` 使用的节点 `/sys/module/mifan_rpm/parameters/p_rpm`，来源标记为 `mifan_rpm`（已在固件 `1.0.10.499` 确认）。`rpm: 0` 表示传感器报告零转速，`fans: []` 表示没有可用读数。

历史曲线的 `maxFanRpm` 取当次快照中各风扇的最高转速，单位为 RPM。没有读数的采样点和升级前未记录转速的历史点均返回 `null`，对应曲线留空。实测的零转速绘为 0 RPM。

存储容量采样前先通过当前进程的 `/proc/self/mountinfo` 精确核对配置的池挂载点，采样后复核同一挂载记录。挂载信息不可读、目标未挂载或挂载记录在采样期间变化时，容量字段返回 `null`、`source` 为 `unavailable`，历史中的 `storagePercent` 与 `storageUsedBytes` 同样为 `null`；不会把卸载后遗留目录所在的文件系统容量作为池容量。挂载核验只读取内核挂载信息，不遍历池目录或发出唤醒命令；RP05 卸载后的具体容量返回行为及现有容量查询的休眠影响仍需实机核实。

存储池曲线使用每分钟记录的原始已用字节数 `storageUsedBytes`：以最新采样为窗口终点，选取过去 24 小时内最早的有效字节读数作为零点，后续各点展示相对该起点的净变化（占用增加为正，空间释放为负）；纵轴以 `0` 为中心对称，最小跨度为 `±500 MB`（`1 MB = 1,048,576` 字节），并随窗口内最大绝对变化自动扩展。若早期历史仅有占用率或当次容量不可用，对应字节数返回 `null`，曲线在缺口处断开且空值不参与基准与纵轴计算。

当页面可见时，工作台通常每 `2` 秒刷新 `live`、每 `15` 秒刷新 `details`。需要注意 `available: false`、`null`、空列表和计数 `0` 各自表达不同状态——例如 Docker 服务未开启时同样会返回空列表和 `0` 计数，界面应先判断 `docker.available` 再展示容器数目。

## UPS 状态、计时与 Windows 同窗监测

- `ups.state` 报告原厂供电状态，`ADAPTER` 表示市电，`UPS` 表示电池，`DISABLE` 表示未连接。无法读取时可能为 `null`，未识别的原值在下一次 `watch` 查询中用 `UNKNOWN` 表示。`connected` 可为 `true/false/null`。`health` 报告固件健康读数；`devicePower` 的 `wake/sleep` 描述原厂存储电源状态。`sampledAtMs, sampleAgeMs` 提供时间和新鲜度。
- `policyEnabled` 是已保存的开关，初始默认关闭。`shutdownAfterSec` 默认为 300 秒。`timer.active, elapsedSec, remainingSec, startedAt, bootId` 描述当前连续电池供电周期；正常采样间隔和最近可信采样的短服务重启可续计，超过 30 秒没有可信电池采样则重新确认连续性并计时；`startedAt` 为 Unix 秒。持续电池供电满时长且复核仍符合条件，插件才向系统请求关机。恢复市电或关闭策略可取消尚未提交的倒计时。
- `timer.shutdownRequest` 可为 `null, pending, accepted, failed, unconfirmed`。进入请求阶段后，`timer.active` 为 `false`、`remainingSec` 为 `null`，界面应继续展示请求结果。`accepted` 表示系统已接收请求，最终关机需另外观察。失败或未确认时，若策略仍生效且电池仍供电，按 30 秒间隔重试，可读 `timer.retryInSec`。`requestRevision` 在发起或更新关机请求、重置已启动的计时时递增。失联时界面应标明最后采样时间。
- 官方 Windows 窗口展示配对标识 → 机主在 LAN 面板授权 → 官方窗口以该标识领取票据。随后向票据的 `origin` **根路径**请求 `GET /api/ups-monitor/sample`，仅携带 `X-UPS-Monitor-Key`，采用 `credentials: "omit"`。Hub 返回 `{ok, sampledAtMs, ups}`，浏览器的 CORS 预检使用 `OPTIONS /api/ups-monitor/sample`。该通道只授权读取 UPS 样本；票据应保存在页面内存中。

## 错误与处理

| 场景 | 响应及处理 |
| --- | --- |
| 会话失效或写请求校验失败 | 401 或 403，重新从原工作台打开并读取当前会话。部分错误仅含 `ok:false, error` |
| 无效模式、`historyCursor`、配对标识、字段或请求体 | 查询参数、策略或配对写入参数有误返回 400；从错误入口读取配对、领票或修改配对返回 403 |
| 策略更新乱序 | 409，读取响应的 `ups` 还原服务端状态。持久化失败时返回 500 |
| 领票或采样失败 | 403 `UPS_MONITOR_NOT_PAIRED` 表示尚未配对或提供的客户端标识无效，401 `UPS_TICKET_INVALID` 需要重新领票；Hub 返回 503 `PLUGIN_UNAVAILABLE` 时保留最后一次有效采样并标明非实时 |

## 运行环境

服务单元 `xiaomi-device-manager.service` 从 `/data/plugin/xiaomi-device-manager/current` 运行，业务请求经专用 Unix socket 转发，`127.0.0.1:18080` 仅作探活端口；历史趋势、策略、倒计时与配对状态保存在 `/data/plugin/xiaomi-device-manager/state`。[后端实现](../adapters/devicemanager/runtime/server.py) · [设备管家设计与断电实测](../adapters/devicemanager/DESIGN.md) · [Hub 只读采样入口](../hub/server.py)

UPS 双通道采样以 `ups.timer.bootId` 和 `ups.sampleBootMs`（本次启动的单调毫秒）标识同一次采样。同采样按 `requestRevision` 区分处理结果；`sampleAgeMs` 用于过期判断，`sampledAtMs` 用于显示。
