# 小米云备份（`micloudbackup`）接口与架构契约

本文档定义第一方插件「小米云备份（`micloudbackup`）」的部署参数、安全边界、核心协议约定与后端 HTTP API 契约。

- **定位**：直接从小米云服务（`i.mi.com` 及区域站点）拉取相册、视频、云录音、云盘、云笔记（含待办清单与私密笔记）、通讯录、短信与通话记录备份到小米 NAS，不经过用户电脑或手机中转；支持多小米账号常驻、高可用冷换签、端到端加密（高级数据保护）6 位验证码解锁与私密目录隔离存储。
- **阶段范围**：当前已覆盖官方网页端全部 **7 类备份任务**（云相册、云录音、云盘、云笔记、通讯录、短信、通话记录），共用账号池、全局串行队列、运行记录、校验补拉、单账号 MiPush 多水位实时触发与 Hub 通知中心。所有云端同步均严格只读（仅发送 HTTP `GET` 请求），且不会因云端删除而删除 NAS 本地已备份文件。

## 1. 插件身份与部署契约

| 字段 | 约定值 | 说明 |
| :--- | :--- | :--- |
| 插件 ID | `micloudbackup` | 全局唯一标识 |
| 显示名称 | `小米云备份` | 市场与工作台标题 |
| `pluginId` / `sortid` | `11007` | 原生投影键为 `xmhubapp11007` |
| 通信方式 | `entry: {"type": "unix-http"}` | 复用 Hub `plugin_sdk/runtime.py` 鉴权代理 |
| 回环参考端口 | `18128` | 实际业务流量经 Unix Socket 转发 |
| Unix Socket | `/run/xmhub-micloudbackup/http.sock` | 权限 `0600`，`RuntimeDirectoryMode=0700` |
| 程序目录 | `/data/plugin/micloudbackup/current` | 只读代码与静态前端产物 |
| 持久状态目录 | `/data/backup/plugins/micloudbackup/state` | 权限 `0700`，保存配置、凭据与 SQLite 账本（`0600`） |
| 最低 Hub 版本 | `1.3.2` | 复用 `unix-http` 宿主运行时 |
| 运行依赖 | Python `3.12` 标准库 + 系统 `libcrypto` / `openssl` CLI | 零 `.so` wheel 与零 `pip` 现场依赖 |

## 2. 安全、隐私与平台约束

1. **鉴权与隔离**：所有 `/api/*` 请求均由 Hub 网关和 `sdk_http.py` 强制校验 `REMOTE_USER == owner`，仅机主可访问。多小米账号之间严格隔离 `passToken`、`serviceToken`、`trust_device_auth_token`、E2EE `appKey`、同步账本与任务配置；任何接口响应与日志均**禁止**回显明文凭据、密钥、6 位验证码或带签名的媒体下载链接。
2. **数据池边界与延迟建目录**：所有用户可选的目标目录均经 `hub.security.DataPoolSandbox` 严格限制在 `/nas/pool0/<owner>/data` 内，拒绝宿主机系统分区、`/data`、`/nas/pool0/*/bak`、跨机主目录与符号链接逃逸。配置保存与只读浏览**不会**在存储池中自动创建目录，仅在首次实际写入文件时延迟创建，避免无谓唤醒休眠机械盘。
3. **私密相册（`1000`）剥离与双阶段路径校验**：
   - `/api/accounts/albums` 会将 `albumId == "1000"` 从普通相册列表中剥离，单独放在 `privateAlbum` 字段返回，避免「全选普通相册」意外同步私密内容。
   - 启用私密相册备份默认不勾选，首次开启须经前端二次确认并随保存请求提交 `privateAlbumConfirmed: true`。
   - 私密相册目标目录由「父目录选择（`privateParentPath`）+ 子文件夹名称（`privateFolderName`）+ 自动加点隐藏开关（`privateHideDot`）」构成，后端执行**严格双阶段校验**：
     - **第一阶段（原始输入）**：复用 `validate_subfolder_name()` 校验非法字符、控制字符、Windows 保留名及长度，并额外拒绝输入中出现**任何点号 `.`**（防止用户输入 `.`、`..`、`.foo` 或拼接后形成路径穿越）。
     - **第二阶段（生效名称）**：按 `privateHideDot` 决定生效目录名（如 `.<folderName>`），再次校验字符长度（`<= 120`）与 UTF-8 字节数（`<= 255`），拒绝 `.`、`..`、受保护暂存目录名（如 `.xiaomi-plugin-hub-staging`、`.xmhub-*`），检查父目录下大小写不敏感重名冲突（`SUBFOLDER_CASE_CONFLICT`），并经 `DataPoolSandbox` 复核最终路径满足 `final_path.parent == parent_host` 且 `final_path.name == effective_name`。
4. **单机主闪存保护、分块续传与 SQLite 兼容性**：大文件 4 MiB 分块下载与流式解密直接在目标目录的隐藏暂存子目录（`.xmhub-micloud-tmp/`）中完成，校验通过后原子提交并清理暂存；正常备份、缺失补拉和另存副本使用不覆盖已有文件的原子操作，只有明确选择覆盖补拉时才使用 `os.replace`。跨目录提交遇到 `EXDEV` 时，先复制到目标目录内的隐藏临时文件，再原子提交；若文件系统不支持安全提交，则保留原文件并报告失败。整个下载与提交过程不使用 `/data` eMMC 或 `/tmp` `tmpfs` 存放媒体数据。对于多块大文件（分块数 >= 2），停止或瞬时网络失败时会保留已通过明文 SHA-1 校验的 `.b<idx>.part` 分块供下次重试复用；超过 7 天的未完成分块、云端已删除（`50050`）项、清空失败列表及删除未共享目录的任务时会安全清理对应暂存（清理流程绝不创建目录、绝不跟随符号链接）。同步账本使用单进程、单 UID SQLite，强制 `PRAGMA journal_mode=DELETE`（**严禁 WAL**），规避小米 NAS 系统 `libsqlite3` 的 `/dev/shm` `-shm` 权限兼容性问题。
5. **无损归档、可选 XMP 伴随文件与可选 JPEG EXIF 补写**：默认严格保持云端原始字节不变（仅同步文件系统 `mtime = dateTaken`），云端删除文件不会删除 NAS 已备份文件。任务提供两个独立默认关闭的元数据开关：① **无损 XMP 伴随文件（`xmpSidecar`）**：在原媒体旁原子写入 `<原文件名>.xmp`（保留原扩展名），记录拍摄时间、相册名与 `exifInfo` / `geoInfo` 中可用字段，不修改原文件字节；② **JPEG EXIF 补写（`exifBackfillJpeg`）**：仅作用于缺少 `DateTimeOriginal` 的 JPEG 图片，不改视频/HEIC/RAW，且在界面显著提示修改字节会导致本地 SHA-1 与云端不一致。多个任务落盘同一目标目录时，后端会在请求云端下载元数据前优先按本地原名与碰撞后缀校验云端 SHA-1 及跨任务账本记录的落盘 SHA-1（`disk_sha1`），命中即零下载复用。
6. **Hub 全局通知中心接入**：后端通过 `vendorModules` 随包携带 `hub/notification_reporter.py` 向 `/run/xiaomi-plugin-hub/notifications.sock` 异步上报排队、运行进度及终态。异常终态（失败、部分失败、凭据过期、E2EE 需重解锁）保留通知；正常完成在手动触发、校验/补拉完成或定时/实时触发且有新增文件时保留；手动停止、取消排队与定时或实时空跑（新增 0 且失败 0）自动静默收起。

## 3. 核心协议与加密约定

1. **登录与无感冷换签**：
   - **扫码登录（主路径）**：直接请求 `account.xiaomi.com/pass/serviceLogin?sid=i.mi.com&_json=true&_locale=zh_CN` 与 `longPolling/loginUrl` 获取可复用 `passToken`，轮询确认后跳过未签名跳转链，立即通过 `pc_silent`（携带 `trust_device_auth_token`）与 `i.mi.com/api/user/login` 冷换签获取 `serviceToken`。
   - **账号密码登录**：支持手工输入、主动刷新图形验证码、短信/邮箱二次验证（优先 `trust=true`）以及小米双重认证 `TRUST_DEVICE`（`_flag=33554432`，覆盖设备 6 位验证码与推送弹窗确认），同样经冷换签获取 `serviceToken`。上游返回 2 种及以上可用验证方式时，后端先完成预检而不自动发送短信、邮件或推送，待用户选定并确认后才触发发送，且尊重 `showFastUpdateEmailLink` 与 `code=0 + location`（`reason=2` 拦截）等上游标记。登录失败时按官方中文文案映射常见错误码，`identity_list`、`identity_preflight`、`identity_send`、`identity_verify` 与 `identity_push_poll` 仅记录有限的数字方式枚举与脱敏状态。
   - **导入 cURL / `passToken`（兜底）**：兼容 bash、PowerShell 与 cmd 风格的 DevTools cURL 或手动填写 `userId` + `passToken`，通过实时校验后才会落盘。
   - **Cookie 保护**：临时登录会话遵循服务端对验证码状态及当前作用域内新签发凭据的明确撤销；冷换签仅在跳转完整成功并取得有效 `serviceToken` 后更新已保存的会话，防止异常回包覆盖原有凭据。冷换签具备单账号互斥锁与失败冷却，区分瞬时服务故障与凭据失效。
2. **端到端加密（Keybag）解锁与分块解密**：
   - 通过 `GET /mic/keybag/v1/getEncInfo` 获取 `e2eeStatus`、`zone`（覆盖 15 个 HSM 区域公钥）、`serverSignZone`、`nonce` 与 `maxAppkey.appKeyVersion`；处理 `/common/check` 的 `code: 308` 区域重定向。
   - `POST /mic/keybag/v1/keybagCaptchaPush` 向机主小米设备推送 6 位验证码；用户输入后使用临时 RSA-2048 密钥对（OAEP-SHA1 + AES-256-GCM(AAD)）调用 `getAppkeyTokenByCaptcha` 与分页 `getAppkeyByToken`（每页 5 条），同时拉取并持久化 `gallery` 与 `micloud` 两个命名空间的全部历史版本密钥。
   - 现代分块接口 `/gallery/{image|video}/storage` 与 `/gallery/share/{image|video}/storage` 下，历史未开启 E2EE 的文件携带 `kss.secure_key`（流式 RC4），开启 E2EE 后的文件携带 `encryptInfo`（解包 `recordKey` 并严格校验末尾 4 字节**大端序 CRC32**，按块使用 `calcBlockIv(recordIV, blockIndex)` 执行 AES-256-CTR）。每个 4 MiB 分块和最终整文件均校验明文 SHA-1；私密相册（`1000`）复用同一把 `gallery` `appKey`。若 KSS 返回小米域隐式端口 `http://` 分块地址，下载器会优先尝试升级为 `https://`，失败时在公网 80 端口安全白名单内回退原始地址。
3. **原生 MiPush 实时事件触发同步**：
   - 仅当某账号下至少存在 1 个同时满足「已启用（`enabled: true`）」且「开启实时触发（`realtimeEnabled: true`）」的受支持任务（云相册、云盘、云笔记、通讯录与短信）时，后端才会为该账号启动 1 条零第三方依赖的 MiPush v7 守护线程；无需求时保持零连接、零线程。
   - 连接先经公开 HTTPS GSLB（`https://resolver.msg.xiaomi.net/gslb/...`，禁止跟随重定向）解析小米推送网关，仅接受公网单播 IP 且端口属于 `{5170, 5222, 443}` 的节点（显式拒绝 NAT64、保留段、内网与回环地址；解析失败时回退官方域名 `app.chat.xiaomi.net:5170`），并强制开启 TLS 1.2+ 证书与主机名校验。认证采用 `XIAOMI-PASS` 签名（小米线协议要求 SHA-1）绑定 `serviceToken`，空闲期间每 `180 s` 发送 16 字节 `PING` 保活（同时识别空载荷与 `cmd="PING"` 的响应帧为有效 `PONG`）。
   - 监听器仅在内存中维护多业务水位表（`micloud.gallery.sync` → 云相册、`micloud.cloud.disk.sync` → 云盘、`micloud.note.sync` / `micloud.todo.sync` → 云笔记与待办、`micloud.contact.sync` → 通讯录、`micloud.sms.sync` → 短信）：首次连接收到的 `iq type="result"` 快照仅建立基线而不触发同步；断线重连后收到的 `result` 快照或日常 `iq type="set"` 推送（先回发 `SECMSG` ACK）在某个受监听水位发生变化时触发 `60 s` 尾缘防抖（连续变动最长等待 `300 s`），随后仅将对应账号下启用且开启实时触发的匹配类型任务按 `triggerType: "realtime"` 入队（仅收到 `micloud.todo.sync` 时仅唤醒 `includeTodo: true` 的云笔记任务）。若收到推送时任务因目录冲突无法入队，本次进程内的待同步事件会合并保留；目录冲突解除后，仍启用且开启实时触发的任务会补排一次，无须等待下一次推送。遇到 `token-expired`、`invalid-token` 或 `KICK` 时直接复用 `MiCloudClient.silent_renew()`；若确认凭据失效，则暂停该账号监听并标记 `auth_expired`，等待重新登录后恢复。云录音与通话记录暂无官方推送水位，不展示空壳实时开关。
4. **云录音（`sfs/ns/recorder`）协议与边界**：
   - 沿用现有 `i.mi.com` 会话，通过 `GET /sfs/ns/recorder/dir/0/list?offset=...&limit=500&_dc=...` 分页拉取活跃录音条目，按官方前端 `mo()` 右向切分规则解析时长、类型码（`0` 普通录音、`1` 通话录音、`2` FM 录音、`3` 应用录音；未知码归入普通录音）、录制时间与联系人/号码，并剥离通话/应用录音的内部 `xx@` 前缀以获得干净原名。
   - 下载凭证来自 `GET /sfs/ns/recorder/file/{id}/block/storage?ts=...`，未开启 E2EE 时使用 `kss.secure_key`（RC4），开启 E2EE 时使用既有 Keybag 解锁保存的 **`micloud` 命名空间** `appKey` 解包 `recordKey` 并按 4 MiB 分块执行 AES-256-CTR 解密；与云相册共用统一的续传、限速、明文 SHA-1 校验、原子无覆盖落盘与任务自身去重管线。
   - 云端已删除错误码为 **`50202`**（兼容 `50050`）。实测云端回收站（`/sfs/ns/recorder/deleted`）内的条目调用只读 `block/storage` 会直接返回 `50202`，因此插件**不开放**回收站备份开关，也不会擅自调用 `recover` 或 `delete` 篡改云端状态。
   - 实测 MiPush v7 水位快照中不含录音专属水位，因此云录音任务不展示空壳实时开关（后端强制 `realtimeEnabled: false`），保留手动触发与定时策略作为触发方式。
   - 默认严格保持音频原始字节不变（仅同步 `mtime = recordedAtMs`）。提供两个默认关闭的可选开关：① **无损 JSON 伴随文件（`metadataSidecar`）**：在音频旁原子写入 `<原文件名>.json`，仅输出白名单语义元数据，**严禁**写入 `extraInfo.encryptInfo` 等内部字段；② **MP3 专属 ID3v2.3 标签补写（`audioTagBackfillMp3`）**：仅作用于不含 `ID3` 头且通过 MPEG Layer III 帧头校验的 `.mp3` 文件（自动跳过 M4A / AAC / ADTS / AMR / WAV 等非 MP3 格式），流式补写后同步记录 `disk_sha1` 供深度校验与去重使用。
5. **云盘（`drive/v2`）协议、目录树与三模式同步**：
   - 沿用现有 `i.mi.com` 会话，通过 `GET /drive/v2/user/folders/children?parentId=0&pageNo=...&limit=100`（读取 `records` 数组）获取根目录文件夹与散落文件计数，通过 `GET /drive/v2/user/records/sync?limit=200&syncToken=...` 增量/全量同步目录树节点并持久化至 SQLite `drive_nodes` 表（强制 `PRAGMA journal_mode=DELETE`）。所有 `status != "normal"` 或 `privacyStatus != "NORMAL"` 的节点均会被过滤，且仅执行只读 `GET` 请求。
   - 云盘目录和文件在同一父目录下共享命名空间，按清洗后的 SMB 大小写不敏感名称（含 Unicode 规范等价）检查冲突。正常名称保持可读；仅冲突项追加稳定的节点 ID 摘要，必要时缩短名称并保留常用文件后缀。任务账本新增 `drive_path_segments` 表记录名称归属，保留已分配的历史路径，避免增量、全量刷新、删除或其他节点重命名导致路径被重新分配。旧账本自动兼容；已有备份的历史目录优先保留其路径，不能被 SMB 等价的文件名占用，原有独占文件也不会因无历史备份的同名目录而被改名。存在共享路径时正常备份会分离仍可从云端获取的文件，保留有歧义的旧文件，先完成正常备份再补拉。补拉按旧账本记录的物理路径逐级核验目录归属，不因云端已搬迁而改变旧路径所属目录；无法确认归属时先正常同步，合法隐藏目录与正常云盘同步一样可重建。失败重试仅清除已明确不可下载的节点记录，缺失缓存本身不代表云端删除；只有完整全量快照可据此清理缺失的失败记录。
   - 下载凭证来自 `GET /drive/v2/user/files/download?ids=["<fileId>"]`，非空文件复用既有 `micloud` 命名空间 4 MiB 分块下载、断点续传、限速、E2EE AES-256-CTR / RC4 解密与 SHA-1 校验管线；零字节文件（`size == 0`）直接通过隐藏暂存目录原子落盘。云端已删除/不可用错误码覆盖 `11004`、`20001`、`50050`、`50202`，撤回云盘隐私授权返回 `53003`。
   - 支持**全盘备份（`all`）**与**指定顶层文件夹（`selected`，可选同时包含根目录散落文件 `includeDriveRootFiles`）**，并提供三种同步模式（**三种模式均绝不因云端删除而删除 NAS 本地备份**）：
     - **`smart`（智能备份，默认）**：云端重命名或移动时，若本地旧文件未被修改（SHA-1 一致）则原子迁移至新路径以避免双份冗余；文件内容修改时，先将旧版无覆盖归档至任务根目录 `_history/<原相对路径>/<文件名>.<时间戳><后缀>` 再写入新版。
     - **`append_only`（只增不减）**：云端重命名或移动时，保留原位置旧文件并在新位置另存副本；文件内容修改时，先将目标位置旧版归档至 `_history/` 再写入新版。
     - **`strict`（严格同步）**：云端重命名或移动时，若本地旧文件未被修改则迁移至新路径；文件内容修改时直接原子覆盖为最新云端版本（不保留 `_history/` 旧版）。
   - 云盘已接入单账号 MiPush 监听（水位 `micloud.cloud.disk.sync`），与云相册共用同一条推送长连接，按任务类型独立分发触发。
6. **文本类 E2EE 解密与结构化归档（云笔记、通讯录、短信、通话记录）**：
   - **文本端到端解密**：沿用 Keybag 解锁保存的 `micloud` 命名空间 `appKey` 解包 `recordKey`（校验大端序 CRC32），识别 16 字节固定魔数头后以 AES-256-GCM（`aad = b""`）解密文本密文；导出的 JSON 均递归剥离 `encryptInfo`。
   - **云笔记与待办（`note`）**：通过 `GET /note/full/page` 拉取普通笔记与文件夹，启用私密笔记时额外请求 `GET /note/full/folder?folderId=2`（与普通笔记彻底隔离，复用私密相册的二次确认与禁点号双阶段路径校验）；笔记正文支持 XML 转 Markdown、思维导图大纲渲染与 `GET /file/full/v2?type=note_img` 附件下载（回退 `/file/full`）；同时可选同步 `GET /todo/v1/user/records` 至 `todos/todos.md` 与 `todos/todos.json`，并支持 `noteArchiveHistory` 控制修改时是否将旧版归档至 `_history/`。
   - **通讯录（`contact`）**：双轨拉取标准 vCard 3.0（`GET /contacts/export`）与结构化 JSON（`GET /contacts/initdata?syncTag=0&syncIgnoreTag=0&limit=400`，失败时自动回退解析 vCard），同时按需下载联系人头像（`GET /file/full?type=ico`）；仅在内容变更时于 `snapshots/` 写入时间戳快照，支持 `contactSnapshotRetention`（`0` 为无限保留，范围 `0..365`）。
   - **短信（`sms`）与通话记录（`calllog`）**：两者接口完全独立。短信拉取 `GET /sms/full/thread`、`/sms/full/thread/{tid}/pagination` 及可选收藏短信 `GET /sms/locked`；通话记录拉取 `GET /phonecall/full`。两者均以只增不减方式按记录 ID 合并入无损 JSON，可选导出 UTF-8 BOM CSV 与（短信）按联系人归档的 Markdown 对话，并支持自动关联云端通讯录显示「姓名 (号码)」。读写统一受 `64 MiB` 单文件容量上限约束：超限时返回 `STRUCTURED_ARCHIVE_TOO_LARGE` 并原样保留旧归档而不覆盖；若主归档 JSON 缺失但仍存在账本记录或派生产物，普通同步会拒绝覆盖并报 `STRUCTURED_ARCHIVE_MISSING`，须先恢复主归档或通过校验补拉显式重建。
   - 短信三个列表以明确的分页结束标志或既无续页标志、游标也未推进的空数组结束；空页的有效游标推进时仍继续读取下一页。收藏短信续页需要明确非空的主游标；次游标缺省或为 null 时保留上一页的值，未明确结束时不得清空已取得的次游标。非空页无结束标志且游标缺失或停滞、续页游标无效或循环，以及短信或通话记录含无效条目时，中止同步而不覆盖历史归档。无显式结束标志的空页哨兵及其余多页边界仍待 RP05 与真实账号只读验证。
   - **校验与补拉**：结构化任务的快速/深度校验覆盖已落盘的 Markdown、JSON、vCard、CSV、附件与头像的存在性、非符号链接、大小与 SHA-1（跳过音视频/云盘在线删除探活）；补拉时对 `contact`、`sms`、`calllog`、`todo` 等集合文件按批次单次拉取云端数据后逐项执行 `redownload` / `overwrite` / `copy` / `forget`。

## 4. HTTP API 契约

所有接口挂载在插件根路径的 `/api/` 下，返回 `Content-Type: application/json; charset=utf-8` 与 `Cache-Control: no-store`。成功响应均包含 `{"ok": true, ...}`，失败响应包含 `{"ok": false, "error": "中文说明", "errorCode"?: "CODE"}`。POST 请求体须为 JSON 对象（上限 `64 KiB`）。

### 4.1 状态与账号管理

登录换签或会话校验遇到明确的临时网络故障时返回 `502 NETWORK_ERROR`，不误报凭据失效；若并行登录期间同一账号已被另一请求新增，返回 `409 ACCOUNT_ALREADY_EXISTS`，不覆盖已有账号。异步扫码登录的此类失败通过扫码状态接口的 `error` 状态及说明返回。

| 方法与路径 | 说明 |
| :--- | :--- |
| `GET /api/state` | 返回全局队列与运行态、全部账号脱敏摘要（`accountId`、`maskedUserId`、`nickname`、`status`、`quotaUsedBytes`、`quotaTotalBytes`、`quotaLevel`、`e2eeStatus`、`e2eeUnlocked`、`maxAppKeyVersion`、`localMaxAppKeyVersion`、`lastCheckAt`、`lastError`、`realtimeStatus`（枚举：`disabled` / `connecting` / `connected` / `reconnecting` / `auth_expired`）、`realtimeLastEventAt`）、全部任务摘要（含 `realtimeEnabled`）、最近运行记录及 `runHistoryLimit`。 |
| `GET /api/accounts` | 仅返回全部账号脱敏摘要 `accounts`，供工作台账号页签局部刷新。 |
| `GET /api/tasks` | 仅返回 `defaultDataRoot`、`queue` 与全部任务摘要 `tasks`，供工作台任务页签局部刷新。 |
| `POST /api/accounts/login-qr/start` | 可选 `{"reloginAccountId"?: "..."}`。启动异步扫码会话，返回 `flowId`、`qrDataUrl`、`timeoutSec` 与 `status: "waiting"`。 |
| `GET /api/accounts/login-qr/status?flowId=...` | 非阻塞查询扫码状态（`waiting` / `scanned` / `completed` / `expired` / `error` / `cancelled`）；完成后附带 `account` 摘要。扫码被拒绝或服务持续异常返回 `error`，不误报二维码过期；会话不存在返回 `404 QR_FLOW_NOT_FOUND`，需重新获取二维码。 |
| `POST /api/accounts/login-qr/cancel` | 请求 `{"flowId": "..."}`，立即取消并清理扫码会话。 |
| `POST /api/accounts/login-password/start` | 请求 `{"account": "...", "password": "...", "captchaCode"?: "...", "flowId"?: "...", "reloginAccountId"?: "..."}`。返回 `status`（`"completed"` / `"captcha_required"` / `"twofa_required"`）；如需图形验证码返回 `flowId` 与 `captchaDataUrl`，由用户手工输入图片中的字符；如需二次验证返回 `flowId`、`channel`、`maskedTarget`、`devices`、`challengeSent` 与 `availableChannels`（存在 2 种及以上可用方式时 `challengeSent` 为 `false`，须由用户显式确认发送）。验证码会话失效时返回 `404 LOGIN_FLOW_NOT_FOUND`，须使用账号密码重新发起登录。 |
| `POST /api/accounts/login-password/captcha-refresh` | 请求 `{"flowId": "..."}`，主动刷新当前密码登录的图形验证码，成功返回 `flowId` 与新的 `captchaDataUrl`；保留当前会话并由用户重新输入图片中的字符。明确未建立连接时返回 `502 LOGIN_CAPTCHA_FETCH_FAILED`（可继续刷新）；会话失效或无法确认刷新结果时返回 `404 LOGIN_FLOW_NOT_FOUND`（重新发起账号密码登录）；同一会话正在处理其他请求返回 `409 LOGIN_FLOW_BUSY`（稍后重试）。 |
| `POST /api/accounts/login-password/twofa-select` | 请求 `{"flowId": "...", "channel": "device_push" 或 "device_code" 或 "phone" 或 "email"}`，在当前 2FA 会话内选定验证方式并触发推送或发码（亦用于重新推送/重发）；成功发码后，上游若提供有效等待时间，响应会附带可选的 `resendCooldownSec`（秒，首次自动发码亦同）。当前方式的验证码已成功发送时，等待期间可输入验证码、切换方式或取消；若重发或切换方式被明确拒绝且此前当前短信/邮箱验证码已成功发送，则可能返回原方式的 `channel`、`challengeSent: true` 及 `sendError`：表示此次发送未成功，但可尝试提交此前收到的验证码，是否有效以小米校验为准。若发送时遇到网络异常且未确认会话失效，也可能保留此前明确已发的当前验证码，并提示本次发送结果未知，不将新发送冒认为成功。没有已确认发码的当前方式或会话已失效时，不声称旧码仍可提交。成功切换方式或进入新的验证步骤后，不复用先前的验证码。若设备推送上一条轮询仍在途，短时等待其结果；预算耗尽时返回 `409 LOGIN_FLOW_BUSY`，不发送新验证请求，保留原设备确认流程，用户可稍后重试或取消。会话仍有效时可以选择其他验证方式。 |
| `GET /api/accounts/login-password/twofa-status?flowId=...` | 查询设备确认进度。返回 `twofa_required` 时，`challenge` 是同一会话的下一步验证要求；停止原轮询，等用户选择并确认。`completed` 附带 `account` 摘要；带 `terminal: true` 的错误表示不能重发旧步骤，其余状态为 `idle` / `waiting` / `expired` / `error`，会话不存在返回 `404 LOGIN_FLOW_NOT_FOUND`。 |
| `POST /api/accounts/login-password/verify` | 请求 `{"flowId": "...", "code": "..."}`，提交设备、短信或邮箱验证码。只有 `completed` 且附带 `account` 时才算登录成功；如返回 `twofa_required`，沿用同一 `flowId`，清空前一步输入，根据新方式等待用户再次确认发送，即使只剩一种方式也不会自动发送。验证码错误时返回 `LOGIN_2FA_WRONG`，可在原会话内重试；未触发发送前提交返回 `400 LOGIN_INVALID_INPUT`。 |
| `POST /api/accounts/login-password/cancel` | 请求 `{"flowId": "..."}`，取消密码登录会话并终止对应的设备推送轮询线程。 |
| `POST /api/accounts/import-credentials` | 请求 `{"curlText"?: "...", "userId"?: "...", "passToken"?: "...", "deviceId"?: "...", "trustDeviceAuthToken"?: "...", "serviceToken"?: "...", "reloginAccountId"?: "..."}`。实时验证通过后保存或更新账号。 |
| `POST /api/accounts/refresh` | 请求 `{"accountId": "..."}`。刷新账号资料、配额与 E2EE 状态（必要时触发冷换签）。 |
| `POST /api/accounts/delete` | 请求 `{"accountId": "...", "deleteTasks"?: true}`。移除账号凭据、E2EE 密钥与可选关联任务（**不会**删除 NAS 上已备份的媒体文件）。 |
| `POST /api/accounts/e2ee/push` | 请求 `{"accountId": "..."}`。向机主小米设备推送 6 位 E2EE 验证码。 |
| `POST /api/accounts/e2ee/unlock` | 请求 `{"accountId": "...", "code": "123456"}`。提交 6 位验证码并拉取 `gallery` 与 `micloud` 密钥。常见错误码：`E2EE_CODE_WRONG`（`14000000`）、`E2EE_CODE_EXPIRED`（`32002`）、`E2EE_RATE_LIMITED`（`10000000`）。 |
| `GET /api/accounts/albums?accountId=...&refresh={0,1}` | 返回普通与共享相册列表 `albums`（**不含 `1000`**）以及独立的 `privateAlbum: {present, albumId: "1000", name, count}`；`refresh=0` 优先返回缓存，`refresh=1` 强制向云端重新拉取。 |
| `GET /api/accounts/recorder-summary?accountId=...&refresh={0,1}` | 返回云端活跃录音总数 `totalCount` 与官方 4 类计数列表 `categories`（`recorder`、`phonecall`、`fm`、`app`）；`refresh=0` 优先返回缓存（300 秒），`refresh=1` 强制向云端重新拉取。 |
| `GET /api/accounts/drive-folders?accountId=...&refresh={0,1}` | 返回云盘根目录下的普通活跃顶层文件夹列表 `folders`（`folderId`、`name`、`modifyTime`）、散落文件数 `rootFileCount` 与总条目数 `totalRootCount`；`refresh=0` 优先返回缓存（300 秒），`refresh=1` 强制向云端重新拉取。 |
| `GET /api/accounts/note-summary?accountId=...&refresh={0,1}` | 返回普通云笔记数量 `noteCount`、文件夹数 `folderCount`、私密笔记数量 `privateNoteCount`、待办数量 `todoCount` 与文件夹计数列表 `folders`；`refresh=0` 优先返回缓存（300 秒），`refresh=1` 强制向云端重新拉取。统计仅使用完整分页的列表元数据，不拉取笔记详情或解密正文；无法读取私密列表或任一列表不完整时返回错误，不以 0 代替未知计数，也不缓存失败结果。 |

提交图形验证码或二次验证码后，若未继续进入下一验证阶段且登录失败，则保留具体错误信息，并重新发起登录；`LOGIN_FLOW_BUSY`、`LOGIN_INVALID_CODE` 和 `LOGIN_2FA_WRONG` 可在原会话内重试。

### 4.2 存储目录与备份任务

| 方法与路径 | 说明 |
| :--- | :--- |
| `GET /api/storage/dirs?parent=...` | 只读浏览 `/nas/pool0/<owner>/data` 下的直接子目录，不自动创建目录。 |
| `POST /api/storage/mkdir` | 请求 `{"parent": "...", "name": "..."}`。经 `validate_subfolder_name` 与 `DataPoolSandbox` 校验后创建子目录。 |
| `POST /api/tasks/save` | 新建或更新备份任务（`taskType` 支持 `"gallery"`、`"recorder"`、`"drive"`、`"note"`、`"contact"`、`"sms"`、`"calllog"`；编辑已有任务时不可更改 `taskType` 或所属在线账号，且当任意类型任务正在运行时修改 `targetDir`、私密开关/有效私密目录或备份范围均返回 `409 TASK_RUNNING`）。<br>**目录独占与空目录硬约束**：全部 7 类任务实行统一的「一任务一独占目录」策略——任意两个不同任务（无论是否同类型或同账号）的普通目标目录与有效私密目录均禁止共用或相互嵌套（按 SMB 大小写/Unicode NFC 等价路径和真实路径比对），违规保存或执行写入型同步/补拉时返回 `409 TASK_DIR_CONFLICT`，且不会自动移动或删除历史文件；同一任务的私密目录也不能与主备份目录、其上级目录或云笔记保留目录（`_history` / `todos`）重叠（返回 `400 PRIVATE_DIR_CONFLICT`）。新建任务或将已有任务迁移至新目录时，目标目录与新增/变更的私密目录须为空目录或尚未创建的安全目录（保存前与首次写入前双校验，非空返回 `409 TASK_DIR_NOT_EMPTY`）；已有单任务在未更换目录时正常兼容续跑。遗留冲突配置会在任务状态中动态返回 `blockedCode` / `blockedReason`，自动触发会记录去重阻塞提示，并在用户拆分目录后自动恢复。<br>通用字段：`id?`、`name`、`accountId`、`taskType`、`targetDir`、`schedule`（`"manual"` / `"1h"` / `"6h"` / `"12h"` / `"24h"` / `"daily"`）、`dailyTime`（`HH:MM`）、`speedLimitKBps`（`0..1048576`）、`enabled`。<br>云相册字段：`selectedAlbumIds`（自动剔除 `"1000"`）、`selectedSharedAlbumIds`、`includePrivateAlbum`、`privateAlbumConfirmed`、`privateParentPath`、`privateFolderName`、`privateHideDot`（上述私密开关与确认字段须为严格 JSON 布尔值，非法类型返回 `400 TASK_INVALID_PARAM`）、`dirPreset`（`"album_flat"` / `"album_ym"` / `"album_ym_dash"` / `"ym_flat"` / `"ym_album"`）、`mediaFilter`（`"all"` / `"image"` / `"video"`）、`xmpSidecar`（默认 `false`）、`realtimeEnabled`（默认 `false`）、`exifBackfillJpeg`（默认 `false`）。<br>云录音字段：`selectedCategories`（非空子集，取值 `"recorder"` / `"phonecall"` / `"fm"` / `"app"`）、`dirPreset`（`"category_ym"` 默认 / `"category_flat"` / `"ym_category"` / `"ym_flat"` / `"flat"`）、`metadataSidecar`（默认 `false`）、`audioTagBackfillMp3`（默认 `false`）；后端强制 `realtimeEnabled: false` 且不含私密相册。<br>云盘字段：`driveScope`（`"all"` / `"selected"`）、`selectedDriveFolderIds`、`includeDriveRootFiles`（`selected` 时至少须选择 1 个文件夹或勾选根目录文件）、`driveSyncMode`（`"smart"` 默认 / `"append_only"` / `"strict"`）、`realtimeEnabled`（默认 `false`，监听 `micloud.cloud.disk.sync`）。编辑已有云盘任务若变更目标目录将重置账本同步状态（保留运行记录与磁盘文件），仅变更范围时重置增量游标。<br>云笔记字段：`includeTodo`（默认 `true`）、`noteArchiveHistory`（默认 `true`）、`includePrivateNotes`（默认 `false`）、`privateNotesConfirmed`（首次启用必传 `true`）、`privateParentPath`、`privateFolderName`（禁点号双阶段校验）、`privateHideDot`（上述私密开关与确认字段须为严格 JSON 布尔值，否则返回 `400 TASK_INVALID_PARAM`）、`realtimeEnabled`（默认 `false`，监听 `micloud.note.sync` 及可选 `micloud.todo.sync`）。<br>通讯录字段：`contactSnapshotRetention`（`0..365`，默认 `0` 表示无限保留）、`realtimeEnabled`（默认 `false`，监听 `micloud.contact.sync`）。<br>短信字段：`smsIncludeLocked`、`smsExportMarkdown`、`smsExportCsv`、`smsLookupContacts`（均默认 `true`）、`realtimeEnabled`（默认 `false`，监听 `micloud.sms.sync`）。<br>通话记录字段：`calllogExportCsv`、`calllogLookupContacts`（均默认 `true`）；后端强制 `realtimeEnabled: false`。<br>返回 `task`、`privateEffectivePath` 与 `cursorReset`。 |
| `POST /api/tasks/delete` | 请求 `{"taskId": "..."}`。若任务正在运行则先停止，再删除任务配置与账本记录（不删除已备份媒体文件）。 |
| `POST /api/tasks/run` | 请求 `{"taskId": "..."}`。将任务加入全局串行队列（同一时刻仅运行 1 个任务，单文件下载并发 2 个 4 MiB 分块）。 |
| `POST /api/tasks/stop` | 请求 `{"taskId": "..."}`。取消排队中或通知停止运行中的任务。 |
| `GET /api/tasks/failed?taskId=...` | 返回该任务当前的失败文件列表（文件名、相册名、错误码/原因、重试次数、时间）。 |
| `POST /api/tasks/retry-failed` | 请求 `{"taskId": "..."}`。将失败列表中的文件重新入队重试（云端已删除 `50050` 自动标记跳过）。 |
| `POST /api/tasks/clear-failed` | 请求 `{"taskId": "..."}`。清空失败项列表并同步清理这些失败项残留的暂存分块，不影响已同步账本与游标。 |
| `POST /api/tasks/verify` | 请求 `{"taskId": "...", "mode": "quick" 或 "deep"}`。将本地完整性校验任务加入全局串行队列（`quick` 检查存在性与文件大小，`deep` 逐文件重算 SHA-1 比对账本 `disk_sha1`）。对于已确认云端与本地均已删除的文件（包括增量同步已标记 `cloud_deleted` 的条目，或校验时在线探测返回 `50050` 的本地缺失条目，单次校验在线探测上限 50 项，按持久化游标轮转；网络或认证异常时不判定为删除，下次校验从未完成的探测项继续），自动清理其账本记录且不计入缺失异常。 |
| `GET /api/tasks/verify-report?taskId=...` | 返回最近一次校验摘要与异常明细列表 `report`（含 `status`、`expectedSize`、`actualSize`、`suspectedCorrupted`、`defaultAction`、`cloudDeleted` 及自动清理计数 `prunedDeletedCount`；当云端 >= 64 KiB 且本地为 0 B 或小于云端 50% 时标为疑似损坏并预选 `overwrite`）。 |
| `POST /api/tasks/repair` | 请求 `{"taskId": "...", "actions": [{"itemId": "...", "action": "redownload" / "overwrite" / "copy" / "forget"}]}`。按用户显式确认逐项执行补拉、覆盖重下、保留原文件另存副本或仅移除失效账本记录（`forget`，不触碰本地文件且支持离线执行）；执行中若遇到云端已删除（`50050`），本地文件不存在时自动清理账本与报告记录，本地仍有文件时则保留文件并标记 `cloudDeleted: true` 供用户决定是否移除记录。 |
| `GET /api/runs?taskId=...&limit=...` | 查询运行记录（状态、触发方式 `manual` / `schedule` / `realtime` / `retry` / `verify` / `repair`、开始/结束时间、下载/跳过/失败数、传输字节数、摘要信息）及当前保留上限 `runHistoryLimit`。 |
| `POST /api/runs/settings` | 请求 `{"limit": 30 或 50 或 100}`。更新运行记录保留上限并立即裁剪超出条数的旧记录（调大上限时不回补已删除记录），返回 `runHistoryLimit`、`deletedCount` 与裁剪后的 `recentRuns`。 |
| `GET /healthz` | 由 `sdk_http.py` 统一响应，任务运行期间返回 `deferUpdate: true` 以推迟自动更新。 |

## 5. 原位重建（离线原型）

删除备份任务后，用户可以保留原目录中的文件。原位重建旨在先核验这些文件，再由用户决定如何处理冲突，尽量避免重复下载。目前仅有独立的 Python 原型，尚未接入工作台、HTTP API 或真实任务创建；第 4.2 节的七类任务新建、目录迁移验空及目录独占规则保持不变。

- **清单与归属**：调用方提供同账号、同任务类型和范围的完整云端清单（`CloudEntry`），包括稳定项目 ID、已按现有规则分配的相对落盘路径、文件或目录类型以及可得的大小与 SHA-1。调用方须以 `manifest_complete` 明确分页完整性、保留正确的路径映射（特别是云盘名称预约），负责目标根的独占及其他任务归属校验。原型不会根据文件名猜测历史路径归属。
- **内容核验**：文件大小和 SHA-1 一致时无需重复下载；文件名或大小单独匹配不算核验成功。EXIF 或音频标签补写导致本地字节不同时，仅接受调用方提供的同账号、同任务类型、同项目可信历史账本证据（`LedgerEvidence`），且当前云端 SHA-1、本地落盘 SHA-1 和大小必须与证据相符。删除旧任务会清理旧账本及云盘路径分配记录，没有可信外部历史证据时不能自动采用字节已变的本地文件。JSON、vCard 等缺少云端逐文件摘要的结构化归档不支持按此方式核验复用。
- **扫描与确认**：`plan_rebuild()` 只读扫描，区分完全相同、本地独有、云端独有、内容不同、类型冲突及无法判定。调用方须检查返回计划的 `entries`、`issues` 和 `complete`。清单不全、读取失败、不安全对象或路径歧义等导致扫描不完整时，不允许执行；确认后，调用方须重新取得完整云端清单，以 `current_manifest` 和 `manifest_complete` 传入执行函数。执行前重新扫描本地并比对两次云端清单（仅顺序变化不算变化）；如数据、路径或扫描状态有变化，须重新生成计划并确认。本地扫描跳过下载器的 `.xmhub-micloud-tmp` 暂存目录、发布临时文件，以及任务根目录 `_history/` 下云盘归档留下的 `.xmhub-hist-*.drive.tmp` 普通文件，不清理残留，也不允许云端条目占用这些名字。写入时还须复核目标状态。取消不写入，本地独有文件默认保留。
- **冲突选择**：调用方将用户确认（`confirmed=True`）与 `decisions` 传入 `apply_rebuild()`，后者以相对路径为键，支持以 `"*"` 设定批量默认选择，单项选择优先。对于内容不同的文件，`keep_cloud` 先保留历史原件、再采用云端版本；`keep_local` 保留本地文件且不标为已验证；`keep_both` 保留原件并采用稳定、无命名冲突的副本路径保存云端版本。文件与目录冲突、摘要未知时，仅允许显式保留已有本地对象（目录冲突则保留整个冲突分支），否则先人工处理。保留整个冲突分支时，若子项有矛盾的单项选择，须重新确认。历史归档被本地文件、同名异写目录等挡住或副本路径过长时，会在首次写入前报错。所有选择只影响本地，不上传或删除云端内容。

实现位于 `adapters/micloudbackup/runtime/backend/rebuild.py`。原型的内容获取由调用方注入 `fetch`，使用完整字节数据，仅用于离线合成实验，并非正式大文件下载器。调用方还须提供 `check_ownership`，在执行时持有任务及目标根的独占预约，并通过 `record_verified` 原子持久化最终复核通过的记录。成功执行返回 `verified`（已核验文件）与 `retained`（保留但未纳入本次核验的路径）；两者不重叠。文件操作或最终核验失败可能留下此前安全完成的落盘结果，但不会调用账本提交；应重新扫描再试。重试时，若稳定副本路径已有大小、摘要均相符且未被云端项目预约的普通文件，可复用该副本。原型不新建任务、不推进同步游标、不接入实际账本事务或云端请求。

开发者可从仓库根目录运行离线合成测试：

```sh
python -B -m unittest -v tests.test_micloudbackup_rebuild
```

测试使用临时目录与合成数据，不需要真实 NAS 或账号；它验证的是原型行为，不代表生产流程、真实云端协议或 RP05 实机已验收。
