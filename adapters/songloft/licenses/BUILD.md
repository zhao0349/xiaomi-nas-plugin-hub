# 小爱点歌台的上游组件

Songloft 使用 Apache-2.0 许可证。本插件通过 Go 1.26.2 编译 Linux ARM64 精简引擎，并使用固件已有的 FFmpeg 和 ffprobe。对 `internal/app/app.go` 的修改将非回环 HTTP 请求限制为读取歌曲的 GET 和 HEAD，曲库和播放控制接口只接受 NAS 本机连接。

局域网直连模式由 Hub 向选中的 DLNA 音箱发送播放地址。地址附带一张 HMAC-SHA256 签名票据，限定音箱的 IPv4 地址、歌曲路径和到期时间。`internal/middleware/auth.go` 在引擎收到请求时校验签名，允许音箱在有效期内分段读取同一首歌。插件服务每次启动都会生成新的签名密钥，重启前签发的地址随即失效。

播放页从本机引擎读取曲库已索引的封面。`internal/handlers/music.go` 为封面请求增加了 `local_only=1` 选项。该选项让已有封面仍按上游方式生成缩略图，本地缺少封面时直接返回 404。

对 `internal/handlers/music.go` 和 `internal/services/cache_service_transcode.go` 的修改还为局域网音箱提供多声道 FLAC 的立体声版本。引擎从源文件的 STREAMINFO 读取声道数，通过 Songloft 原有的转码队列调用固件 FFmpeg 混音，缓存可分段读取的 FLAC。音箱使用原有的歌曲地址与鉴权方式。

小米云模式使用上游发布的 `miot.jsplugin.zip` 原包。机主绑定小米账号后，MIoT 可向音箱下发带 Songloft 凭据的歌曲地址。包内保留上游前端和字体声明。MIoT 的许可证及第三方软件声明见同目录文件。

要复现引擎和安装包，在对应版本的 Hub 源码根目录运行以下命令。需要 Git、Python 3.11 或更高版本、OpenSSL、Go 1.26.2，以及项目构建的前端文件。

```sh
python scripts/build_catalog.py --plugins songloft --output artifacts/songloft-catalog
```

构建脚本从锁定的源码快照和标签解析子模块取回代码，应用 `adapters/songloft/patches/lan-media-only.patch`，按 `go.sum` 验证模块，再核对引擎和 MIoT 包的 SHA-256。版本、来源和摘要位于仓库根目录的 `upstreams.lock.json`。已安装插件在 `licenses/rebuild/` 中保留了这份清单、补丁及构建实现。

[Songloft v2.13.14](https://github.com/songloft-org/songloft/tree/v2.13.14) · [MIoT v2026.12.4.1](https://github.com/songloft-org/songloft-plugin-miot/tree/v2026.12.4.1)
