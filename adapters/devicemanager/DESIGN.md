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

- **默认关闭**：全新安装默认关闭自动关机保护（`upsAutoShutdown: false`），须由机主在界面显式开启。
- **计时与二次确认**：策略开启后，连续检测到电池供电（`UPS`）满 300 秒并二次确认仍为 `UPS` 时触发关机执行器，失败重试具备节流保护。
- **状态重置与跨启动边界**：恢复市电（`ADAPTER`）、读取失败/未知或机主关闭策略时立即清除活动倒计时；计时基于开机单调时钟（`CLOCK_BOOTTIME`）与内核 `boot_id`，**同次启动内服务重启保留计时，跨主机重启自动作废旧计时**。

## 4. 通信、认证与接口职责

- **通信与隔离**：生产管理请求经独立 Unix Socket（`/run/xiaomi-device-manager/http.sock`）接入；回环 TCP 端口 `127.0.0.1:18080` 仅开放匿名 `GET /healthz` 探活（`health_only=True`）。
- **认证与防乱序**：除 `/healthz` 外均校验本插件独立会话，未授权返回 `401`；写接口额外校验 `X-CSRF-Token` 与请求来源，不合规返回 `403`。HTTP 接口不暴露任何直接关机或命令执行端点。
- **主要端点**（完整请求/响应字段见 `adapters/devicemanager/runtime/server.py`）：
  - `GET /healthz`：无敏感信息探活。
  - `GET /api/live`：轻量实时遥测快照（前端可见时高频轮询）。
  - `GET /api/details`：慢速详情（SMART、Docker 统计与 24 小时历史趋势）。
  - `POST /api/ups/policy`：切换并持久化 `upsAutoShutdown`（支持 `enabled` 及用于跨请求防乱序的 `clientSeq` / `clientId` 参数）；关闭策略时立即清除活动倒计时。
- **前端轮询约定**：`/api/live` 与 `/api/details` 分别按通道递增请求序号丢弃乱序旧响应，不以墙上时钟 `sampledAtMs` 过滤；页面不可见（`document.hidden`）时暂停轮询，恢复可见时立即刷新。
