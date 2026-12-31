# 开发与运行环境限制

本文件记录小米 NAS 宿主机固件特性、硬件资源边界及客户端宿主壳限制，作为全仓长期可复用的平台知识库。文档严格区分**已确认平台事实**、**根因尚未完全确认的可复用经验**与**待进一步核实边界**。

- **证据适用范围**：下列结论主要采自 **小米 NAS RP05（固件 `1.0.9.464` / `1.0.10.499`）**、**Windows 小米智能存储桌面客户端（`1.0.9 / extVersion 503`、`1.0.10.237`）**、手机端小米智能存储 App WebView 及常见局域网桌面浏览器。特定设备的实测现象不能自动当成所有机型或未来固件的通用保证。
- **原始采证归档**（历史原始现场保留于固定提交，仅作工程查证参考）：
  - [RP05 M5 实机采证与复验](https://github.com/zhao0349/xiaomi-nas-plugin-hub/blob/e1a167f14830cfb8d36672dce54fafc0b4174417/docs/RP05_M5_HARDWARE_ACCEPTANCE.md)
  - [旧客户端兼容与桌面壳排查](https://github.com/zhao0349/xiaomi-nas-plugin-hub/blob/e1a167f14830cfb8d36672dce54fafc0b4174417/docs/LEGACY_CLIENT_ACCEPTANCE.md)
  - [首轮单入口故障与对账调查](https://github.com/zhao0349/xiaomi-nas-plugin-hub/blob/e1a167f14830cfb8d36672dce54fafc0b4174417/docs/RP05-ACCEPTANCE-HANDOFF.md)
  - [M5d 资源开销与视觉走查审计](https://github.com/zhao0349/xiaomi-nas-plugin-hub/blob/e1a167f14830cfb8d36672dce54fafc0b4174417/docs/M5D_AUDIT_REPORT.md)
- **多端分流原则**：局域网浏览器直连、Windows 桌面客户端内嵌、手机端 WebView 各自按实际能力做独立 `switch` 适配，**不得为了将就某一端的宿主壳限制而削弱其他端的已有功能**。

---

## 1. 宿主机、固件与硬件资源约束

小米 NAS 拥有专有固件、分区与目录权限机制，不能直接照搬通用 Linux 服务器的部署经验。

### 1.1 系统与工具链基线（RP05 参考）

| 维度 | 已确认平台事实 | 工程约束 |
| :--- | :--- | :--- |
| 系统与 ABI | Poky / Yocto `5.0.3`，Linux `6.6.35-yocto-standard`，`aarch64`，glibc `2.39`，四核 Cortex-A55 | 外部二进制须核对 ARM64 架构、动态链接依赖与许可证，不能部署 x86 产物。 |
| 内存与文件系统 | 内核可见内存约 `3.73 GiB`，**无 swap**；`/` 为只读 EROFS；`/etc` 与 `/home` 为可写 overlay（`/etc` 的 upper 位于 `/data/etc/upper`）；`/data` 为可写 ext4；`/tmp`、`/var`、`/run` 均为 `tmpfs`；另据社区 RP05 `1.0.10.499` 实测反馈，原厂 `/usr/lib/tmpfiles.d/tmp.conf` 会按 10 天周期清理 `/tmp` 下的久置目录与文件 | overlay 内容不保证跨所有固件 OTA 完整保留，程序、状态与恢复材料须落在持久目录（如 `/data/plugin/`、`/data/backup/plugins/`）；不要把大文件分片、解压暂存或无界日志写进 `tmpfs`，也不要在 `systemd` 单元中将 `StandardOutput`/`StandardError` 或长寿命运行目录指向 `/tmp`（久置目录被清理后重启可能因无法打开输出路径报 `exit 209`），日志默认交由 `journald`，运行期目录优先使用 `RuntimeDirectory=`（位于 `/run`）。 |
| 网关与网络基础 | 固件占用 `80`/`443` 端口；IPv4 `INPUT` 默认 `ACCEPT`；Nginx 市场 FastCGI 请求体上限 `12 MiB`、读取超时 `90 s`；未带认证的客户端 HTTPS 请求返回 `400`；Python 默认 CA 可正常校验证书 | 长耗时操作（拉取镜像、Compose 部署、同步等）走异步任务轮询，不做长连接阻塞；经网关上传的编码后单次请求体控制在 `12 MiB` 以内；不得关闭 TLS 证书校验。 |
| 工具链与路径 | Python `3.12.4`（含 `ssl`、`sqlite3`、`venv`）；systemd `255.4`；OpenSSL `3.2.2`（支持 `-addext`）；`iptables 1.8.10 legacy`（无 `nft`，不保证存在 `xt_comment`）；内核未启用 `CONFIG_SECURITY` / `CONFIG_SECURITYFS`（无 AppArmor / SELinux）。`openssl`/`systemctl` 在 `/usr/bin`，`nginx`/`ip`/`iptables`/`ss`/`smartctl` 在 `/usr/sbin`；常见 root 解锁方式将 `root` 家目录设为 `/home/rootx`，而固件 `/etc/profile` 仅在 `HOME=/root` 时追加 `/usr/local/sbin:/usr/sbin:/sbin`，因此交互式 root SSH 登录 Shell 的 `PATH` 仅为 `/usr/local/bin:/usr/bin:/bin`（不含 `/usr/sbin` 与 `/sbin`），非交互式 SSH 则保留 `sbin`；Docker CLI 与 `rclone` 不在默认 `PATH`；系统默认无 `pip`、Node.js/npm、gcc/make（系统 `libsqlite3` 的 WAL `-shm` 特殊路径见下节） | 交互式引导脚本（`install.sh`、`scripts/deploy.sh`）以及后端与 unit 均须显式补齐标准 `sbin`/`bin` 目录或通过可信绝对路径调用 `/usr/sbin/nginx` 等系统工具，不能依赖登录 Shell `PATH`；构建依赖在开发机解决，不能指望 NAS 现场 `pip install` 或配 `apt` 源；脚本不依赖 `nft`、LSM 或 `xt_comment`。 |
| 命令差异 | BusyBox `find` 不支持 `-delete` | 宿主机脚本须兼容 BusyBox 选项，不能假定存在完整 GNU 工具集。 |
| 外部源可达性 | 部分网络环境下直连 GitHub / GHCR / Docker Hub 可能超时 | 拉取受管二进制或镜像时支持自定义 HTTPS 源与镜像加速前缀，并严格校验摘要或安全镜像名。 |

### 1.2 持久化、存储池、Docker 与启动时序边界

| 边界 | 平台机制与实机观察 | 工程约束 |
| :--- | :--- | :--- |
| 外挂存储池与原厂权限模型 | 机主存储池根目录为 `/nas/pool0/<owner>`：<br>1. **常规业务区 `/nas/pool0/<owner>/data`**：RP05 `1.0.9.464` 实测根目录为 `1770 nassys:<owner>`（无 world 权限），Samba 侧使用 `force user = <owner>`、`directory mask = 0770`；`1.0.10.499` 下普通业务目录属主归机主 UID 与机主主组（实测 `0774`/`0775`），而旧版下载器曾写入过 `nassys` 属主。<br>2. **原厂内置子目录**：`/usr/lib/nas/fs/prepare_user` 会把「我的文档」「我的照片」及 `.AllBackup`、`.AppBackup` 建为 `nassys:<owner>`，把上传暂存 `.temp_upload_dir` 建为 `<owner>:<owner>`。<br>3. **固件动态备份区 `/nas/pool0/<owner>/bak`**：由固件维护的双盘 RAID1 副本目录。 | 插件必须顺应原有属主与组权限，**不得擅自 `chown`/`chmod` 修改数据池顶层目录权限**。注意在带 sticky bit（`1770`）的 `data` 根目录下，机主无法删除归属于其他账号的直属条目，因此下载器等写入进程应使用系统实际分配给机主的 UID 与主组 GID（不能直接从用户名数字截取 UID）。业务子目录由用户自行维护，只读查询不得自动建目录；**严禁枚举、挂载、写入或以任何方式干预 `bak`**。 |
| 跨目录重命名（`EXDEV`） | 池根、机主根与 `data` 目录均呈 `fuse.cfs` 且 `st_dev` 相同，但跨顶层目录执行 `rename(2)` / `os.replace` 仍可能返回 `EXDEV`（可能与配额或子卷边界有关，因不返回 project ID，根因尚未确认）。同目录内从隐藏点暂存子目录提交时，`os.replace` 可实现同 inode O(1) 原子晋升（Samba 默认开启 `hide dot files`）。 | 不要仅凭 `st_dev` 相同就假定跨目录原子 `rename` 可行。需要 O(1) 原子提交时可在目标目录内建隐藏点暂存目录（用完即删且从列表过滤），同时保留流式原子复制兜底。 |
| `fuse.cfs` 已解链匿名文件 `fstat` 异常 | RP05 `/nas/pool0` 的 `fuse.cfs` 上，对创建后即 `unlink` 的匿名文件句柄（例如 `tempfile.TemporaryFile`）执行写入、`flush`、`seek(0, os.SEEK_END)`、读取和关闭均正常且不残留目录项，但调用 `os.fstat(fd)` 会返回 `FileNotFoundError (ENOENT)`；相同操作在 `/data`（`ext4`）或未解链的具名文件上均正常。 | 在数据池上使用匿名临时文件时，不要依赖 `os.fstat(fd)` 获取字节长度或文件元数据；流长度应改用 `seek(0, os.SEEK_END)` 后再 `seek(0)` 回到开头（或改在未解链的具名临时文件上读取 `fstat`）。 |
| 原厂 Docker 分区与引擎 | `/data/docker` 受固件完整性校验保护，改动原厂文件可能导致重启校验失败并卸载分区。RP05 运行 `Docker 20.10.17`（Engine API `1.41`、`overlay2`、systemd `cgroup v2`、RootDir `/data`），CLI 位于 `/data/docker/docker`，无内置 Compose v2，`dockerd` 以 `"iptables": false` 启动；内核支持 `--read-only`、`--tmpfs`、`no-new-privileges`、`--cap-drop ALL`、`--memory`、`--pids-limit`。 | 严禁修改 `/data/docker` 原厂文件；Compose 二进制放在项目自有目录并兼容 Docker `20.10` / API `1.41`。不能默认 bridge 容器可直接出网：RP05 已验证仅追加一条针对容器子网的 `POSTROUTING MASQUERADE` 规则即可恢复出网（**绝不动 `FORWARD` 链**）；该项目提供可选 NAT 补充开关默认关闭，仅在机主明确授权后启用及幂等恢复。 |
| 第三方容器权限风险 | 不少第三方镜像（如 `linuxserver/*` 的 `s6-overlay`）启动时会对 `/downloads` 等固定默认路径递归执行 `chown`，一旦直接挂载 `/nas/pool0/<owner>/data` 会破坏原厂权限导致 SMB 和小米 App 失效；同时容器进程能否写进 `1770` 目录取决于自身真实 UID/GID。 | 挂载数据池时使用隔离容器路径避开初始化递归 `chown`，并向下载进程透传探测到的系统真实机主 `(uid, gid)`（如 `PUID`/`PGID` 与受限 `UMASK`）；未探测到有效属主时拒绝启动。 |
| 官方市场对账与 MPK 边界 | 官方市场刷新时，原厂 `plugincenter` 会把 `<uid>.list` 与 `/data/plugin/server.list` 对账，自动将额外条目按“已下架”执行 `uninstall_offline`，随后 CGI 查询 `control=info` 报错 `5000`；补 `scripts/control` 或健康检查也无法阻止下架。另据社区 RP05 `1.0.10.499` 实测反馈，存储池挂载后 `/etc/syshotplug/pool/40.plugin` 还会执行 `plugincenter boot --third --pool 1` 并调用 `/usr/bin/plugin.sh verify` 核对插件目录 `tmp/` 与 `INFO.abstract` 双层 SHA-256 摘要，失败即触发强制卸载；校验通过后则以非 root 机主用户 `u<UID>` 执行 `scripts/control enable`。 | 严禁靠硬往 `.list` 写非官方条目、修改 `server.list` 或篡改官方公钥/更新渠道来保活；统一采用经实机验证的读取层投影机制（见 [`NATIVE_ENTRY.md`](NATIVE_ENTRY.md)）。 |
| 启动时序与 OTA `crond` 行为 | RP05 启动存在以下关键时序特征：<br>1. `systemd` 初次扫描 unit 早于 `/etc` overlay 挂载（社区 RP05 `1.0.10.499` 实测定位为 `/lib/minas/syspreinit.sh` 在开机数秒后挂载 `/data` 并叠挂 `/data/etc/upper`），因此仅靠 `enable` 无法让自定义服务在首批开机事务中自启（`data.mount` 也属于运行时动态挂载）。<br>2. 固件后期触发 `systemctl daemon-reload` 后，自定义服务虽可见但**不会补跑**已到达的 `multi-user.target`；同时 `/nas/pool0` 就绪明显晚于 overlay，若把 Docker `data-root` 迁入 `/nas/`，固件提前拉起的 `dockerd` 还可能打开 `/nas` `tmpfs` 假空库；固件启动后期也可能重启 Nginx / Docker。<br>3. 固件 Cronie `crond.service`（1.7.2）在 `/etc` overlay 就绪后扫描 `/etc/cron.d/` 下的 `@reboot` 任务（**文件名不能带 `.`**），并在执行前强制 `chdir($HOME)`；固件 OTA 首次开机时 `/etc/syshotplug/ota/01.sysclean` 会删除常见 root 方案使用的 `/home/rootx`，导致未显式设置 `HOME=/` 的任务直接报错 `ERROR chdir failed` 并跳过运行。<br>4. 社区 RP05 `1.0.10.499` 与真机探测均确认：固件热插拔目录 `/etc/syshotplug/pool/` 在存储池挂载（`ACTION=mounted`）时按序号执行脚本（`40.plugin` 之后），且 `/etc/syshotplug/ota/01.sysclean` 在 `PREBOOT` 阶段仅清理 `-type l` 符号链接而不删普通文件（上述三路冗余链与 Docker 假空库单次校正的跨大版本 OTA 完整复测仍待实机验证）。 | 恢复链路配合使用 `xiaomi-plugin-hub-restore.service`、`/etc/cron.d/xiaomi-plugin-hub-restore` 与 `/etc/syshotplug/pool/50.xiaomi-plugin-hub`：<br>- `/etc/cron.d/xiaomi-plugin-hub-restore` 必须显式设置 `HOME=/`，并提供 `@reboot` 与每 2 分钟轻量 `systemctl is-active --quiet xiaomi-plugin-hub-restore.service` 巡检（正常时零 Python 唤醒、不触发停服务运维误拉起）；<br>- `/etc/syshotplug/pool/50.xiaomi-plugin-hub` 须以普通文件部署并以异步方式触发 `--pool-mounted`，避免阻塞热插拔队列；<br>- `boot-restore.sh` 须带文件锁防重入，有界等待目标挂载与固件服务就绪，执行 `daemon-reload` 并拉起恢复服务，配合严格五重条件单次校正 `/nas` `tmpfs` Docker 假空库；<br>- `Type=oneshot` 恢复服务自身不得同步等待排序在它之后的服务；日志经 `logger` 与轮转日志保存，避免写爆 `tmpfs`。 |
| 系统 `libsqlite3` 与跨进程 WAL 一致性 | RP05 系统 `/usr/lib/libsqlite3.so.0`（SQLite `3.45.1`）存在固件硬编码改动，会将 WAL 模式的共享内存文件路径由同目录 `<db>-shm` 重定向至粘滞位目录 `/dev/shm/sqlite-shm-%x-%x`（无环境变量或替代 VFS 可关闭），而系统内核同时开启 `fs.protected_regular = 1`。当 `root` 进程经系统 `libsqlite3` 打开归属机主 `u<UID>` 的 WAL 数据库时，一旦 `/dev/shm` 中遗留有非 `root` 属主的对应 `-shm` 文件，内核便会拦截 `O_RDWR \| O_CREAT`；系统 `libsqlite3` 捕获后静默降级为只读映射并标记 `WAL_SHM_RDONLY`，使读操作正常而所有写事务在 `BEGIN IMMEDIATE` 直接报 `8 SQLITE_READONLY`。若同一数据库还同时由自嵌上游 SQLite 的二进制（使用标准同目录 `<db>-shm`）读写，两套实现会持有一对互不相通的 `-shm` 文件，失去跨进程 WAL 互斥锁保护。 | 严禁在小米 NAS 上让系统 `libsqlite3` 与自带上游 SQLite 的独立二进制混用同一份 WAL 数据库，也不要跨不同 UID 对同一个 WAL 库混写。需要多进程共用数据库时，必须收口到同一套 SQLite 实现、同一个 `-shm` 路径和一致的机主属主身份（例如由受管二进制提供同源桥接通道以机主身份访问）。 |
| 代理、Socket 与任务驻留 | Hub 与第一方插件默认通过独立 Unix Socket 接入 Nginx；传输、断点和定时任务须常驻后端。 | 需配套好 root 进程、`www-data` 代理用户、父目录可遍历权限（`x`）及 socket 权限；服务状态为 `active` 不等于过代理实测可访问；前端页面关闭、销毁或重载不能中断后台长任务。 |

### 1.3 硬件资源边界与保护措施

围绕 `4 核 Cortex-A55 + 3.73 GiB 内存（无 Swap）+ 内置 /data eMMC` 的单机主硬件条件，后端设计须满足以下资源约束：

- **控内存、防无界缓冲**：限制服务并发与连接超时，对容器日志等输出长度不可控的子进程采用有界缓冲读取，大文件扫描、校验与传输坚持流式或分页处理。
- **护闪存寿命与 `eMMC` 空间**：禁止把大型上传/同步分片暂存至 `/data`；高频传输进度保留在内存中，按状态边界或时间/字节间隔批量落盘；断点记录严格遵守**先写数据、再写断点**顺序。
- **少唤醒休眠机械盘**：只读查询绝不在 `/nas/pool0` 自动创建目录，大写入前核查磁盘可用余量；对 `lsblk`、`smartctl`、`docker` 探测使用单飞互斥 + TTL 缓存，查询硬盘健康时配合 `smartctl -n standby,0` 尊重休眠态。
- **给原厂服务留足余量**：限制慢哈希或重 IO 并发任务数，确保不影响 `miot_central`、Nginx、SMB 及 UPS 监控等原厂关键服务。

---

## 2. 小米官方客户端宿主约束

小米智能存储桌面端与手机端内嵌页面不是标准浏览器环境，两端差异明显，具体事实与处理如下。

### 2.1 客户端已确认行为与经验

| 宿主现象 | 性质 | 适配边界 |
| :--- | :--- | :--- |
| Android 上传 `.mihub` 时，机主在小米智能存储 `1.0.10.531` 中遇到点击后未弹出系统文件选择器 | 该版 APK 的 Flutter WebView 会把扩展名转换为 Android MIME 类型；当系统无法识别扩展名时，`EXTRA_MIME_TYPES` 筛选列表中可能包含 `null` 元素，宿主无法解析选择活动时也会直接结束请求（未采集故障手机运行日志）。 | 手动安装须让真实文件输入框直接接收触摸，且在 Android 下传 `application/*` 以兼容二进制与 ZIP 归档（同时避免拉起图片/视频拍摄）；选中文件后由 Hub 校验包内容与签名。 |
| Android 社区插件页未预置 `hs_callHandler`，普通 `<a download>` 会跳出 App 并打开 `127.0.0.1:<port>` 后访问失败（实测于小米智能存储 `1.0.10.531`） | 已确认事实（原生 Flutter WebView 暴露 `flutter_inappwebview` 的 `callHandler`/`_callHandler` 与旧版 `android_webview`，通过 `hs_webCallAppHandler` 接收请求并把异步回调 `hs_appCallBackToWeb` 发往顶层 WebView 窗口；官方内嵌页由 `js-bridge.js` 自行封装） | NVR 等需走 `normal_download` 保存 NAS 文件的页面须自行适配 `flutter_inappwebview` / `android_webview` 协议，并在同源顶层窗口链式挂载 `hs_appCallBackToWeb`（不覆盖既有处理器），同时禁止在手机 App WebView 内回退到 `<a download>` 触发外部浏览器跳转。 |
| Android 小米智能存储 `1.0.10.531` WebView 默认启用 `mediaPlaybackRequiresUserGesture = true`，且外网流量经本地 `127.0.0.1` 代理在 P2P / 中继隧道上复用 | 已确认事实（`1.0.10.531` APK 内 `InAppWebViewSettings` 将 `mediaPlaybackRequiresUserGesture` 设为 `true`，Chromium 按单个 `<video>` 元素记录手势解锁；`libaxon.so` 通过 `TcpProxy` 复用连接，外网阶段性伴随 `proxy pause` / 窗口抖动） | 历史回放等连续播放页面须复用同一个常驻 `<video>` 元素，并在用户点击播放的同步事件栈内解锁有声播放（禁止切段时重建 `<video>` 或并发双开 `Hls` 抢占链路），同时真实同步 WebView 被动暂停与缓冲状态。 |
| 桌面壳给页面路径前加盘符，导致相对请求变成 `/C:/plugin/...` | 已确认事实 | 从入口配置明确读取 `assetBase`，并同时处理有/无尾斜杠入口，不直接依赖 `window.location`。 |
| `_self` 顶层跳转会直接把整个 Electron 宿主窗口替换掉，仅在 `<a>` 上调 `preventDefault()` 拦截不住 | 已确认事实 | 内嵌视图切换改用 `<button>` 且限定在自有容器内部跳转。 |
| 桌面端打不开不带 hash 的裸 `/index.html` | 已确认事实 | 原生入口页面 URL 统一携带 hash（如 `/index.html#/`）并配套 `src/ui/config`。 |
| 客户端通过 `get_app_list` 的 `removable` 字段区分系统应用与市场插件：手机端将 `removable = false` 归入「基础应用」、`type = "plugin"` 且 `removable = true` 归入「应用市场」（且非 `system` 条目打开详情页时会显示原厂「卸载」按钮）；桌面首页则会把 `get_app_list` 不可移除项与 `plugin_list` 已安装插件直接拼在一起，分类不当会出现双入口 | 已确认事实 | 全端（`DEV_TYPE` 1/2/3/4）的 `get_app_list` 均将受管入口标记为 `removable = true`，确保手机端归入「应用市场」且桌面端不重复渲染；`plugin_list` 与 `plugin_control("info")` 仍返回 `removable = false`，同时服务端在 `plugin_control` 拦截非 `info` 请求返回 `2102`（手机端误点原厂「卸载」会提示卸载失败，不影响受管插件与数据）。 |
| 原厂插件路由并非只有一种写法（百度网盘靠客户端切换 hash 路由；迅雷全端直进 `/xunlei.cgi#/home`） | 已确认事实 | 不据此把单一入口形式写死成固件唯一规则，后续新增原生入口投影须实机复验。 |
| 图标 CGI 声明 `image/png`，传入 SVG 会破图 | 已确认事实 | 原生入口图标统一输出 256×256 PNG；工作台页面内部图标可正常用 SVG。 |
| 首屏无样式闪烁 | 已确认事实 | 通过 `<head>` 外置同步加载 `./theme-init.js` 控制首屏主题与样式加载顺序。 |
| 跨 NAS 重启一直没关过的旧客户端窗口切页可能报 `403`，重开客户端即恢复 | **可复用经验（根因尚未完全确认）** | 验收重启恢复时应重新打开页面或新开会话，不把旧窗口残留态的 `403` 当成恢复失败。 |

全仓服务端默认下发严格 CSP（`script-src 'self'; style-src 'self'; base-uri 'none'`）与 `X-Frame-Options: SAMEORIGIN`，前端必须适配严格 CSP，不得全局放宽 `unsafe-inline`、`unsafe-eval`。

### 2.2 Windows 桌面端 `micro-app` 壳专属机制

通过分析桌面客户端打包产物，其底层为 **`Electron 35.7.2` + `Chromium 134.0.6998.205` + `Vue 3.5.18` + `ee-core 4.0.0` + `@micro-zoe/micro-app 1.0.0-rc.24`**。现代 CSS/Web 特性（`backdrop-filter`、Shadow DOM、ES Module、Web Crypto）本身都完整可用，真正触发兼容性异常的是 `ee-core` + `micro-app` 沙箱壳的包装方式：

| 机制 | 桌面端已证实行为 / 经验 | 桌面分支独立处理方式（不影响其他端） |
| :--- | :--- | :--- |
| `file://` 壳与跨源请求头 | 主窗以 `file://` 加载，`fetch` POST 会带空、`null` 或 `file://` `Origin` 与 `Sec-Fetch-Site: cross-site`；手机 WebView 直接访问 `https://<nas>` 属同源 | 仅在通过网关验签认证的 `app_proxy` 通道内兼容此类非网页宿主头（仍拦截未知外部 `http(s)://` 来源）；`lan_direct` 保持严格同源。 |
| `micro-app` 与 `<iframe>` 冲突 | 宿主以 `<micro-app iframe="" disable-sandbox="false" router-mode="state" destroy="true">` 挂载插件，壳内再嵌 `<iframe>` 会引发盘符路径错乱、同源策略和 `X-Frame-Options` 阻塞 | 仅在桌面宿主内将工作台切至 Shadow DOM 内联挂载；手机与浏览器保留各自常规模式。 |
| ES Module 全局域隔离 | 动态 `<script type="module">` 可能跑在 `rawWindow`（`file://`）而不是 `microAppWindow`，拿不到 `__MICRO_APP_PUBLIC_PATH__` | 内联挂载时显式向 `uiAdapter.mount(root, ctx)` 传 `assetBase` 与运行上下文，并支持跨全局域查找适配器。 |
| `ShadowRoot.append()` 崩溃与 CSS 改写 | 宿主对 `DocumentFragment.prototype.append` 的劫持错误转调了 `Element.prototype.append`，在 Shadow DOM 调 `append()` 会抛 `Illegal invocation`；CSS 作用域器也会改写未豁免的选择器，并按逗号切分 `:not(a, b)` 内的子选择器而抬高基础规则优先级 | Shadow DOM 插入子节点统一用 `appendChild()`，外联 `<link rel="stylesheet">` 保留 `ignore="true"`；样式须改用链式 `:not(a):not(b)` 而非逗号分隔的功能伪类。 |
| `rem` 相对单位基准偏移 | `rem` 仍挂在宿主根字号上，受桌面端字号配置影响 | 为插件内部建立独立稳定的字号与布局基准（兼顾缩放），不假设 Shadow DOM 能隔绝一切继承样式。 |
| 浮动子窗的滚动范围 | 调整插件子窗大小时，外层 Chromium 的视口可能仍停留在原高度——同一插件从桌面图标打开时可以滚到底，从市场卡片打开时底部内容却可能被截断。 | 按实际裁切底边计算工作台滚动高度，市场内打开的插件复用市场可见区域并随子窗缩放；验收时务必分别从两种入口打开长页面，滚到底核对末项下边缘及点击响应。 |
| 浮动子窗内全屏浮层与模糊越界 | `micro-app` 壳以 `overflow: hidden` 裁切浮动子窗但未建立 `position: fixed` 包含块，导致弹窗、底部抽屉或 `ModalStack` 的 `position: fixed; inset: 0; backdrop-filter` 遮罩与高斯模糊会覆盖整个桌面客户端窗口；而若把 `contain` 直接加在自身滚动容器上，页面滚动后浮层会随内容上移。 | 仅在 `desktop_micro_app` 分支由外层 `.hg-app-shell` 建立 `contain: layout paint; overflow: hidden` 包含块并作为弹窗、抽屉、浮层与提示条的挂载边界，同时在内层拆出独立的 `.hg-desktop-scrollport` 承载滚动与滚动锁定；`lan_browser` 与 `mobile_app_webview` 保持原样。 |
| 静态资源缓存复用 | Windows 客户端 `1.0.10.237` 按 URL 复用微应用样式，因此同一进程内先后从桌面图标与市场内打开工作台时，实际生效的样式可能不同。 | NVR 桌面入口的样式与模块 URL 均附带构建内容指纹；升级后在不退出客户端进程的情况下分别从桌面图标和市场重开工作台，核对布局一致。 |
| 历史返回拦截与样式覆盖 | `pluginHistoryGuard` 会拦截 `history.back()`/`go(-1)`；宿主还会注入 `user-select: none`、`outline: none`、`font-family: MiSans` 与固定 `localStorage.currentColor = 1` | 内联模式「返回插件市场」改调宿主 `onReturn()` 回调；Shadow DOM 内显式恢复文本可选中、`focus-visible` 焦点环与字体声明，主题属性只绑在插件自身容器上。 |
| 关闭即销毁 & 动态代理地址 | `destroy: true` 关闭窗口即销毁前端状态；客户端还会在 `https://<lan-ip>:443` 与本地 P2P 代理 `https://127.0.0.1:<port>` 间动态切换 | 长耗时操作与状态全部驻留 NAS 后端；前端请求一律基于 `assetBase` 与相对前缀构造，不硬编码主机名和 `:443`。 |
| 顶层 `file://` 下 `<a download>` 与 `Partitioned` Cookie 隔离 | 在 Windows 客户端内点击 `<a download>` 下载带独立 `Partitioned` 媒体 Cookie 的 NVR `/media/` 地址时，Electron 不会为跨源下载导航附带该 Cookie，后端返回 `403` JSON，导致桌面端弹出 `file.json` 且确认后无法保存 | 桌面客户端及所有 App 网关入口禁用 `browserHttp` 并隐藏直链下载按钮；NVR 下载全流程走宿主 `assetBase` + `get_pool_info` + `microApp.dispatch` 原生传输队列，不回退到浏览器链接或外部局域网面板地址。 |

---

## 3. 多端入口分流、安全上下文与兼容性规则

### 3.1 三类入口独立适配

| 入口识别 | 适配方案 |
| :--- | :--- |
| **局域网浏览器直连（`lan_browser`）**<br>独立 HTTPS 端口（如 `https://<nas>:18443/`） | 使用完整标准浏览器特性：独立顶层页、多标签、标准 History 与安全上下文 Web API，不带任何微前端兼容降级代码。 |
| **Windows 桌面端微应用（`desktop_micro_app`）**<br>检测到 `__MICRO_APP_ENVIRONMENT__` / `__MICRO_APP_PUBLIC_PATH__` | 仅在此分支启用 Shadow DOM 内联挂载、显式 `assetBase` 透传、`appendChild()`、`ignore="true"` 与 `onReturn()`。 |
| **手机 App WebView（`mobile_app_webview`）**<br>走固件网关但无桌面微前端标识 | 走同源嵌入分支（支持同源 `<iframe>` 与原生返回清理），不套用桌面 `micro-app` 兼容逻辑。 |

### 3.2 服务端两类网关通道差异
- **`app_proxy` 通道**：承接经小米原厂网关认证与项目反代转发的请求。在验证过可信链路的条件下，兼容 `null`、`file://`/`app://` 等非网页宿主 `Origin` 及伴随的 `cross-site` 元数据，同时继续拒绝不可信第三方网页来源。
- **`lan_direct` / `lan_panel` 通道**：面向局域网浏览器直连，严格执行 Web 同源策略与 `Sec-Fetch-Site` 校验，不继承 App 身份，也不信任客户端自报账号头；回环端口仅开放最小 `/healthz` 探活（`health_only=True`）。

### 3.3 安全上下文、Origin/Cookie 隔离与高级 Web API
- **安全上下文与 HTTPS**：局域网 `http://<nas-ip>[:port]` 在浏览器中不属于安全上下文（`localhost` 除外）。局域网面板默认提供独立 HTTPS（支持自签或替换为自定义受信任证书），但注意：**仅自签 HTTPS 并不保证高级 Web API（如完整剪贴板/目录选择器）可用，客户端仍需信任证书后才构成完整安全上下文**。
- **Cookie 跨端口共享特性**：协议或端口不同虽属于不同 origin（不共享 `localStorage`），但 Cookie **本身不按端口隔离**（RFC 6265 §8.5），绝对不能靠“换一个端口”来隔离两个插件的 Cookie 会话。
- **PC 备份伴侣**主动通过 HTTPS 连接 NAS，浏览器工作台直接从 NAS 获取伴侣状态，无需在本机开放环回监听端口；配对步骤与证书校验见 [Windows 伴侣指南](PCBACKUP_COMPANION.md)。
- **高级 Web API 按需启用**：`File System Access`、`Async Clipboard`、`Service Worker`、`Web Worker`、`Wasm` 等能力按 `CSS.supports()` / 特征检测与安全上下文按需使用，不在启动时批量探权；不支持 `backdrop-filter` 的环境下按消费页面降级为可读性等价的实底样式；浏览器端目录选择仅限本机浏览器上下文且关闭页面即中断，NAS 服务端目录选择完全由已认证后端提供。

---

## 4. 尚未完整确定的平台边界

以下能力尚缺少充分、可跨版本泛化的实机证据，涉及改动时须针对性实测，不预先假定必然支持或不可用：

1. **跨大版本 OTA 保留行为**：已在 RP05 `1.0.9.464 → 1.0.10.499` 核实 `/data`、`/etc` overlay 保留，而 `/etc/syshotplug/ota/01.sysclean` 会删除 `/home/rootx`（`/etc/cron.d/xiaomi-plugin-hub-restore` 已借 `HOME=/` 绕开 `chdir` 阻塞）；但尚未在打包更新后完整验证跨大版本 OTA 的全量恢复稳定性。
2. **手机端小米智能存储 App WebView 细节**：具体内核版本与各高级 Web API 支持上限尚待逐项验证。
3. **跨网络路径行为差异**：桌面端与手机端在不同网络切换方式（局域网直连、P2P 代理、手机蜂窝）下的超时、证书及宿主注入差异仍需按实际路径验证。
4. **SMB 客户端隐藏文件策略**：不同操作系统 SMB 客户端对 NAS 服务端隐藏点暂存目录的默认可见性与权限交互，尚未全平台测全。
