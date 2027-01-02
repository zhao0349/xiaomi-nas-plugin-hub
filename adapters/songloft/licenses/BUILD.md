# 小爱点歌台的上游组件

Songloft 使用 Apache-2.0 许可证。本插件通过 Go 1.26.2 编译 Linux ARM64 精简引擎，并使用固件已有的 FFmpeg 和 ffprobe。对 `internal/app/app.go` 的修改将非回环 HTTP 请求限制为读取歌曲的 GET 和 HEAD，曲库和播放控制接口只接受 NAS 本机连接。

局域网直连模式由 Hub 向选中的 DLNA 音箱发送播放地址。地址附带一张 HMAC-SHA256 签名票据，限定音箱的 IPv4 地址、歌曲路径和到期时间。`internal/middleware/auth.go` 在引擎收到请求时校验签名，允许音箱在有效期内分段读取同一首歌。插件服务每次启动都会生成新的签名密钥，重启前签发的地址随即失效。

播放页从本机引擎读取曲库已索引的封面。`internal/handlers/music.go` 为封面请求增加了 `local_only=1` 选项。该选项让已有封面仍按上游方式生成缩略图，本地缺少封面时直接返回 404。

对 `internal/handlers/music.go` 和 `internal/services/cache_service_transcode.go` 的修改还为局域网音箱提供多声道 FLAC 的立体声版本。引擎从源文件的 STREAMINFO 读取声道数，通过 Songloft 原有的转码队列调用固件 FFmpeg 混音，缓存可分段读取的 FLAC。音箱使用原有的歌曲地址与鉴权方式。

`library-scan.patch` 让扫描器递归访问已配置的音乐源，并保留原生曲目 ID。视频开关按实际视频轨筛选，带内嵌封面的音频仍作为音乐。Hub 通过需要登录会话的本机接口编辑曲库和歌单。编辑使用 Songloft 自身的数据库事务，DLNA 和 MIoT 都能读到保存后的曲序。

`speaker-seek.patch` 为音箱提取视频里的音轨，并用固件 FFmpeg 从小米云请求的跳转位置生成双声道 FLAC。不同起点使用独立的缓存项，支持 HTTP 分段读取；原生 DLNA 的音箱跳转使用 AVTransport 的相对时间指令。

小米云模式基于上游发布的 `miot.jsplugin.zip`。构建脚本核对原包 SHA-256，再应用清单中列出的 MIoT 补丁。`miot-short-track.js` 让播放器依据进度回退量、采样间隔和音箱报告的时长，识别不超过 12 秒的流是否从头重播。`miot-l06a-offset.js` 使用 L06A 音乐播放接口传递整曲地址、毫秒起点与时长，并给此次播放分配标识。`miot-observed-position.js` 读取设备回报，校验它是否对应当前播放，将实际采样时间和位置交给页面。

`miot-paused-seek.js` 在暂停时保存用户选择的位置，继续播放时才向音箱发出定位指令。用户从音箱恢复播放或改播其他内容时，播放器根据音箱回报取消待播位置。

`miot-renderer-handoff.js` 依据云端设备列表与 NAS 本地邻居表中的硬件地址匹配同一台单音箱，并在空闲状态屏蔽其他控制器引起的云端误报，在转由 DLNA 播放时取消旧云队列、清理缓存与续播锚点；当设备配置缺少硬件地址且账号在线时，按需刷新设备列表补全匹配信息。

`miot-qr-login.js` 在同一会话内取码、读取二维码图片并轮询扫码状态。手机确认后，插件用 MIoT 原有的签名算法获取 `micoapi` 授权，通过设备列表接口校验后再保存账号。

`miot-login.patch` 修改引擎的 `internal/jsruntime/runtime.go`，避免在请求和认证日志中写入小米登录地址、请求头、响应正文和账号标识。`internal/jsplugin/api_bridge.go` 中的 MIoT 账号文件通过同目录临时文件原子替换，写入失败时保留先前的账号。

派生版本为 `2026.12.21.0-hub.3`，保留同一插件标识和账号存储。构建时按 Songloft 的算法重算入口与包内容摘要，再核对派生 ZIP 的 SHA-256。离线构建的 `--songloft-assets` 使用上游原包。MIoT 的许可证、前端和字体声明随包保留。

要复现引擎和安装包，在对应版本的 Hub 源码根目录运行以下命令。需要 Git、Python 3.11 或更高版本、OpenSSL、Go 1.26.2，以及项目构建的前端文件。

```sh
python scripts/build_catalog.py --plugins songloft --output artifacts/songloft-catalog
```

构建脚本从锁定的源码快照和标签解析子模块取回代码，依次应用锁定清单中的补丁，按 `go.sum` 验证模块，再核对引擎和 MIoT 包的 SHA-256。版本、来源和摘要位于仓库根目录的 `upstreams.lock.json`。已安装插件在 `licenses/rebuild/` 中保留了这份清单、补丁及构建实现。

[Songloft v2.13.16](https://github.com/songloft-org/songloft/tree/v2.13.16) · [MIoT v2026.12.21.0](https://github.com/songloft-org/songloft-plugin-miot/tree/v2026.12.21.0)
