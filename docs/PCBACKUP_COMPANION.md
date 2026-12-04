# PC 增量备份 Windows 伴侣端规范与使用指引

本文件说明 `pcbackup` 独立 Windows 桌面伴侣（`companion/pcbackup/`）的安全边界、日常操作方法、便携包签名验真与验收进展。本文只约束 `pcbackup` 自身，不影响仓库内其他插件。

## 1. 定位与边界

- **核心定位**：面向单机主，在 Windows 上通过独立绿色便携工具连接 NAS 的 `pcbackup` 服务，把本机选定文件夹**单向非破坏增量备份**到 NAS `/nas/pool0/<owner>/data/` 下的指定目录。
- **不在范围内**：不装高权限 Windows 系统服务，不做卷影复制（VSS 读独占锁文件）、双向同步、镜像删端文件或内网穿透中继，也不引入商用自动更新器。
- **网络与单实例**：伴侣仅向 NAS 发起出站连接；图形界面使用 Win32 `Local\` 命名互斥体和事件（`CreateMutexW` / `CreateEventW`）避免重复启动并支持唤回已有窗口。
- **网页快捷唤起**：伴侣使用固定的本机协议地址 `xmhub-pcbackup://open`，并在当前用户的 `HKCU\Software\Classes\xmhub-pcbackup` 注册协议处理程序。需要注意，该链接只负责唤起伴侣窗口，设备配对与目录授权依然必须在伴侣客户端内完成。

## 2. 安全模型与目录保护

1. **纯出站 HTTPS + 叶证书指纹固定**：
   - 认证配对使用 Hub 网页端签发、10 分钟内单次有效的一次性配对串：`XMHUB-PAIR-V1:<base64url-json>`，内置访问地址（`https://...:18443`）、`pairCode`、有效期与 NAS 局域网 HTTPS 叶证书 `DER SHA-256` 指纹。
   - 伴侣 `PinnedHTTPSConnection.connect()` 在每次 TLS 握手成功后、**尚未发出任何 HTTP 请求行和凭据之前**校验服务端叶证书指纹；一旦指纹不符立刻断开，零字节泄露，同时严格拒绝明文 HTTP 降级与 `3xx` 重定向。
2. **每设备独立 Bearer 令牌 + 系统级 DPAPI 加密**：
   - 配对成功后，NAS 颁发每设备独立高熵不透明 Bearer 令牌（服务端只持久化 `SHA-256` 哈希，不保存明文；独立于 30 天网页管理员会话，网页退出或过期不影响后台续传）。
   - Windows 本机将令牌经当前用户作用域的 Windows DPAPI（`CryptProtectData`、`dwFlags=0`，不使用机器作用域）加密存入 `secrets.dpapi`，决不落盘 NAS 管理密码或 Cookie。
   - Hub 网关与 `pcbackup_service.py` 对伴侣令牌按 **HTTP 方法与精确路径双层白名单**放行（仅限配对换票、心跳、任务拉取、会话/计划/分片/提交与任务状态上报，绝不做前缀通配放行），无法触碰其他 Hub 管理路由或吊销控制；每次分片与提交都检查 `job.deviceId` 与实时吊销状态。浏览器跨源请求及 `app_proxy` 通道均不允许混入伴侣 Bearer 鉴权。
3. **本机目录独立授权与过滤规则**：
   - 已授权目录清单与稳定 `sourceId` 由 Windows 伴侣自己管，只向 NAS 同步只读目录列表；NAS 网页新建任务时只能从这些 `sourceId` 下拉选取，不允许远端输入任意路径反查 Windows 磁盘。
   - 文件扫描使用 `realpath`、`commonpath` 与 `O_RDONLY | O_NOFOLLOW` 防越权；自动排除系统保护目录（`$RECYCLE.BIN`、`System Volume Information`）及常规临时文件（`*.tmp`、`~$*`、`*.crdownload`、`*.part`、`Thumbs.db`、`desktop.ini`）；默认正常备份 `.gitignore`、`.env.example` 等常规隐藏点文件，明确跳过符号链接、NTFS 联接点（Junction）、云盘脱机占位符与 `.del` 结尾文件并向界面报告跳过明细。
   - 本机点击暂停或撤销某目录授权立刻生效，NAS 端下发远端触发指令无法绕过；取消配对或吊销设备**永不删除 NAS 数据池里已备份好的历史文件**。

## 3. 日常使用说明

1. **首次下载并打开伴侣**：在需要备份的 Windows 电脑上打开 NAS 的「PC 备份」工作台，点击「下载 Windows 便携包」（工作台会直接展示随签名插件附带的正式伴侣版本与 ZIP 摘要）。按下方步骤完成验签后解压整个便携 ZIP，将解压目录放置到打算长期存放的位置，再双击启动 `xiaomi-pcbackup-companion.exe`；自 `0.2.0` 起，图形版首次运行就会自动为当前 Windows 用户登记网页打开方式，无需管理员权限。
2. **从网页打开并配对**：在同一台电脑上打开 NAS 的「PC 备份」工作台，点击 **打开 Windows 伴侣** 并在浏览器提示中允许打开（若伴侣已在系统托盘运行则会直接显示原窗口）。首次配对时，先在工作台点击「生成配对串」、核对 NAS 地址与证书指纹，再把一次性配对串复制到伴侣「NAS 连接」页中点「验证并连接」；随后切换到「备份目录」点击「添加目录」，授权需要备份的本机文件夹即可（已配对设备可直接打开伴侣查看同步任务）。
3. **新建任务与增量同步**：
   - 回到 NAS 网页端「新建单向增量备份任务」，选中这台电脑与要备份的本机源目录，选好 NAS 目标文件夹与执行频率（定时任务若错过时间，伴侣下次开机/重开时会自动补跑）；
   - 同步采用 `4 MiB` 分块增量（每批最多 `1000` 文件支持 `50,000+` 大目录、2 路并发、`/api/jobs/session` 断点续传、写入前版本校验及可自愈本地 SQLite 哈希缓存），点「刷新」即可见实时进度及跳过/失败逐项说明；
   - 恢复文件时直接打开电脑上的 NAS SMB 共享或小米 NAS 客户端，从任务对应的 `/nas/pool0/<owner>/data/...` 目标目录直接拷贝回本机即可。

## 4. 便携产物与签名验真

- **产物结构**：通过 `PyInstaller --onedir` 构建为便携目录 `xiaomi-pcbackup-companion-<version>-win-x64.zip`，解压即包含共享 `_internal/` 依赖的双入口——桌面图形端 `xiaomi-pcbackup-companion.exe`（无控制台黑窗、高 DPI 缩放、4 面板视图、系统托盘、`HKCU Run` 可选开机自启）与命令行工具 `xiaomi-pcbackup-cli.exe`（适合脚本或计划任务调用）。
- **下载与验签**：从同一版本的伴侣 Release 成对下载便携 ZIP、ZIP 的 `.sig` 签名、更新清单 `companion-release.json` 及其分离签名 `companion-release.json.sig`，统一放入同一目录后，在可信项目源码根目录执行 `python scripts/verify_pcbackup_companion.py --release-dir <下载目录>`。脚本会使用仓库固定的发行公钥验证清单与 ZIP 的签名，并核对清单中的文件大小和 SHA-256 摘要；如需额外比对公钥本身，可附加 `--public-key-sha256 <可信指纹>` 参数。当前伴侣 `0.2.0` 的下载入口仍指向原联合发行版 `v1.1.0`。[项目发行公钥](../.github/release-signing.pub)
- **首次启动提示**：清单中的 `"authenticodeSigned": false` 表示 EXE 采用项目分离签名，暂未加签 Windows Authenticode 代码签名，因此首次双击运行可能会触发「Windows 已保护你的电脑」拦截提示；完成上述验签后，可点击「更多信息」核对程序名，自行决定是否继续运行。

## 5. 常见问题排查

- **点击网页按钮后没有弹出窗口**：请先确认同一台 Windows 电脑上已经运行 `0.2.0` 或更高版本的图形端；如果刚升级或移动过解压目录，先从系统托盘退出旧版伴侣，再从新目录手动启动一次即可。若在小米客户端内无法交给 Windows 处理该协议，改用本机浏览器访问 NAS 局域网面板即可正常唤起。
- **移除便携程序**：如果之前启用了开机自启，先在伴侣「设置与日志」页面关闭该开关并从托盘退出程序；删除整个解压目录后，可在当前用户的终端执行 `reg delete "HKCU\Software\Classes\xmhub-pcbackup"` 并确认，即可清除登记在当前用户下的网页协议处理项。
- **NAS 更换 HTTPS 证书后同步被阻断**：如果你重装或手工替换了 NAS 上 `:18443` 面板的 `lan-cert.pem` 证书，伴侣端会立刻检测到指纹不匹配并进入 `tls_mismatch` 拒绝发令牌。确认证书变动确系本人所为后，在网页端吊销旧设备、生成新配对串重绑即可，NAS 端原有备份目录无需清空（指向原目录继续增量）。
- **为什么 `.del` 结尾文件没有备份上去**：NAS 端把 `.del` 作为历史保留后缀，扫描阶段会明确过滤这类源文件名并在任务「跳过/失败明细」如实列明原因。
- **本地哈希缓存损坏**：`cache.sqlite3` 仅用作比对加速，即使意外断电损坏，`CacheDB` 也会自动将其重命名为 `cache.sqlite3.corrupt.<ts>` 并重建新库，之后运行一次「完整校验扫描」即可重新与 NAS 对齐。

正式便携包的签名、SmartScreen 首次启动、重新登录 Windows 后的自启，以及 RP05 配对、恢复和上传期间共享目录的可见性，见[验收基线](VALIDATION.md)。
