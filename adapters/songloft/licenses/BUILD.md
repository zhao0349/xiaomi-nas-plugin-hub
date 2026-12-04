# 小爱点歌台的上游组件

Songloft 使用 Apache-2.0 许可证。本插件通过 Go 1.26.2 编译 Linux ARM64 精简引擎，修改了 `internal/app/app.go` 的 HTTP 请求处理。音箱可从局域网读取带有效凭据的本地歌曲，曲库和播放控制接口通过 NAS 本机访问。引擎使用固件已有的 FFmpeg 和 ffprobe。

MIoT 使用上游发布的 `miot.jsplugin.zip` 原包，机主安装插件后即可绑定小米账号。包内保留上游前端和字体声明。MIoT 的许可证及第三方软件声明见同目录文件。

要复现引擎和安装包，在对应版本的 Hub 源码根目录运行以下命令。需要 Git、Python 3.11 或更高版本、OpenSSL、Go 1.26.2，以及项目构建的前端文件。

```sh
python scripts/build_catalog.py --plugins songloft --output artifacts/songloft-catalog
```

构建脚本从锁定的源码快照和标签解析子模块取回代码，应用 `adapters/songloft/patches/lan-media-only.patch`，按 `go.sum` 验证模块，再核对引擎和 MIoT 包的 SHA-256。版本、来源和摘要位于仓库根目录的 `upstreams.lock.json`。已安装插件在 `licenses/rebuild/` 中保留了这份清单、补丁及构建实现。

[Songloft v2.13.14](https://github.com/songloft-org/songloft/tree/v2.13.14) · [MIoT v2026.12.4.1](https://github.com/songloft-org/songloft-plugin-miot/tree/v2026.12.4.1)
