# 发行素材、许可与历史参考记录

各插件发行包均由仓内适配目录生成，其中 WebDAV 正式包内嵌经过 SHA-256 校验的官方 ARM64 `rclone`，摄像头录像正式包则内嵌基于固定官方源码与仓内补丁构建、同样固定 SHA-256 的 ARM64 `mibee-nvr`；具体发行素材清单见 [`upstreams.lock.json`](../upstreams.lock.json)，构建与验签方法见 [`DEPLOYMENT.md`](DEPLOYMENT.md)。

本项目原创部分采用 `GPL-3.0-only` 授权，并在引导归档及 Windows 便携 ZIP 顶层以及各插件包的 `runtime/licenses/project/` 下附带许可全文与适用范围；桌面运动评测工具中的 ViBe C 核心、标注页以及基于 MiBee 的评测代码保留各自授权，分发源码时一并保留对应声明。[项目授权范围](../COPYING.md) · [评测工具来源](../scripts/nvr-motion-eval/README.md)

## 1. 市场与插件图标

插件市场顶栏与 11 款插件共使用 12 枚 `256 × 256` 透明 PNG 图标（市场入口位于 `hub/web/icon.png`，各插件位于 `adapters/<id>/assets/<id>.png`），打包时同步写入安装包与目录的 `icons/` 下；各插件工作台顶栏图标在 `npm run build` 时同步至 `adapters/<id>/ui/icon.svg`（`motrix` 同步为 `adapters/motrix/ui/icon.png`）：

| 图标 | 设计或来源 | 许可与署名说明 |
| :--- | :--- | :--- |
| 社区插件市场 | [购物袋与插件方块](../assets/icons/hub-store.svg) | 本项目原创 |
| 设备管家 | [双盘位 NAS](../assets/icons/devicemanager.svg) | 本项目原创 |
| Docker 管理 | [层叠货柜](../assets/icons/dockerctl.svg) | 本项目原创 |
| PC 备份 | [显示器与备份时钟](../assets/icons/pcbackup.svg) | 本项目原创 |
| WebDAV 文件桥 | [互传文件夹](../assets/icons/webdav.svg) | 本项目原创 |
| 小爱点歌台 | [音箱与音符](../assets/icons/songloft.svg) | 本项目原创 |
| 摄像头录像 | [半球摄像头](../assets/icons/nvr.svg) | 本项目原创 |
| 115 云备份 | [云端归档托盘](../assets/icons/115sync.svg) | 本项目原创图案，服务名称仅用于标识备份对象 |
| 阿里云盘备份 | [折角文档与云朵](../assets/icons/aliyundrivesync.svg) | 本项目原创图案，服务名称仅用于标识备份对象 |
| 小米云备份 | [相框与云朵下载](../assets/icons/micloudbackup.svg) | 本项目原创图案，服务名称仅用于标识备份对象 |
| qBittorrent | [5.1.4 官方 ICO](https://github.com/qbittorrent/qBittorrent/blob/33e5e772200b5e2f9d23af8870ce7436ec216faa/src/icons/qbittorrent.ico) 256 像素原始 PNG 帧 | HVS 原作，Atif Afzal 矢量化修改；官方标注 GPL-2.0-or-later，本包按 GPLv3 随附于 [`adapters/qbittorrent/licenses`](../adapters/qbittorrent/licenses) |
| Motrix | [1.8.19 官方应用图标](https://github.com/agalwood/Motrix/blob/a0a1fe90f7e9f6d305ed2b512f62c8d36c2fb95a/build/256x256.png) 裁剪全透明外边并缩放 | Dr_rOot，MIT 许可；原文与处理说明随附于 [`adapters/motrix/licenses`](../adapters/motrix/licenses) |

两个下载引擎官方图标仅用于标识对应底层引擎，相关商标权利归各自权利人所有。若后续重绘 10 枚原创 SVG（位于 [`assets/icons`](../assets/icons)），需在开发机使用以下工具链导出覆盖入库 PNG：

```sh
python -m pip install resvg-py==0.5.0
python scripts/export_icons.py
```

## 2. WebDAV 随包二进制（`rclone v1.75.0`）

WebDAV 适配器固定嵌入官方 Linux ARM64 版 `rclone v1.75.0`（在线与离线构建均强校验其 SHA-256 摘要，参见 [`adapters/webdav/spec.json`](../adapters/webdav/spec.json) 与[官方下载地址](https://downloads.rclone.org/v1.75.0/rclone-v1.75.0-linux-arm64.zip)）。

- **依赖声明**：根据二进制内 Go 1.26.5 构建信息梳理了 244 个模块的版本、下载地址、校验和与许可全文，及嵌入式 `rclone-web v1.1.11` 与标准库声明，完整存放在 [`RCLONE-DEPENDENCIES.txt`](../adapters/webdav/licenses/RCLONE-DEPENDENCIES.txt) 与 [`RCLONE-SOURCE-NOTICES.txt`](../adapters/webdav/licenses/RCLONE-SOURCE-NOTICES.txt)。日后升级 `rclone` 版本时必须用新文件的 `go version -m` 重新核对更新。
- **LGPLv3 / MPL-2.0 静态链接说明**：`rclone` 本体使用 MIT 许可，官方二进制静态链接了 LGPLv3 的 `cloudsoda/sddl` 和 MPL-2.0 组件。随包清单列出与二进制相符的模块版本、源码入口和重新链接步骤。对外提供二进制时，在同一下载页给出对应源码与重链接材料的免费获取入口，并在分发期间维持可用；上游地址失效时由发布方提供镜像。[随包说明](../adapters/webdav/licenses/RCLONE-NOTICE.txt)

远程访问随包提供 frp 官方 Linux ARM64 发行包中的 `frpc v0.67.0`。构建器校验压缩包和客户端的 SHA-256，仅将客户端写入插件。frp 使用 Apache-2.0 许可，链接模块的版本、版权和许可见[随包声明](../adapters/webdav/licenses/FRPC-NOTICES.txt)。[上游发行包](https://github.com/fatedier/frp/releases/tag/v0.67.0)

## 3. 摄像头录像引擎 MiBee NVR

Hub 和插件工作台的前端资源目录含 `react.LICENSE.txt`，列出实际打包的 React、React DOM 和 Scheduler 版本与许可。录像工作台另附 hls.js、mpegts.js 及内嵌组件的来源和许可。[播放器声明](../adapters/nvr/ui/assets/mpegts.js.LICENSE.txt) · [前端依赖锁](../package-lock.json)

摄像头录像插件随包提供的 MiBee NVR `v0.15.0-hub.11` Linux ARM64 ELF，基于官方源码提交 `5a6ed9679648d7f9655ddfea55693def9175ebaf` 与仓内 [`human-archive.patch`](../adapters/nvr/patches/human-archive.patch) 构建，除保留人类可读原片目录与命名、无覆盖发布、墙钟切段、新旧归档恢复及本地 `hub-sql` 桥接外，还回移了上游五项稳定性修复（RTSP 断连重连退避稳定期与下限、SQLite 批量查询分块防参数超限、HLS 60 秒退休 muxer 过渡窗与安全响应守卫、录像 MP4 `stss` 关键帧同步表写入）。引擎以独立进程提供 API 与录制服务，工作台则使用插件自带的前端页面，因此构建时不编译上游 Web 应用，并由管理器为带能力标记的构建显式启用上游的无 UI 运行选项。[对应上游源码](https://github.com/Mi-Bee-Studio/MiBeeNvr/tree/5a6ed9679648d7f9655ddfea55693def9175ebaf)

该二进制采用 AGPL-3.0-only（附带上游针对 `pkg/` 的链接例外，对 `internal/` 的补丁同样沿用 AGPL-3.0-only）。录像工作台「存储与引擎」页面已给出固定的上游源码链接，以及本版补丁、构建脚本和许可证下载入口；对外分发时，发行方也须保证接收者能够取得该版本完整的对应源码（包括链接依赖所需的源码与重建材料）。[随包声明](../adapters/nvr/licenses/MIBEE-NVR-NOTICE.txt)

构建器默认调用[可复现源码构建脚本](../scripts/build_nvr_engine.py)，严格锁定 Go 1.26.2、上述官方提交、补丁摘要与 Go 模块校验和，只有最终产出的 ARM64 二进制匹配预设摘要后才允许打包（也可通过 `--mibee-nvr-bin <path>` 复用同源构建缓存）；所有入口均会校验[发行清单](../adapters/nvr/spec.json)，旧版官方二进制仅作来源记录保留，不可替代新引擎。此外，正式验签还会一并核对引擎能力标记与随包源码补丁；离线契约测试虽可在构建与验签时显式传入 `--allow-missing-mibee-nvr`，但该产物不构成完整可发布的 NVR 发行包。

该 ARM64 可执行文件的 Go 构建信息共列出 103 个链接模块，随包清单已记录精确版本、校验和与原始许可，MiBee 随包说明也列出了 go2rtc 的署名、替换 FSM 后的重建方法以及 Paho 选用的 BSD-3-Clause 许可。[Go 依赖清单](../adapters/nvr/licenses/GO-DEPENDENCIES.txt) · [MiBee 发行说明](../adapters/nvr/licenses/MIBEE-NVR-NOTICE.txt)

## 小爱点歌台的 Songloft 和 MIoT

插件使用基于 Songloft v2.13.16 的 Linux ARM64 精简引擎和基于 MIoT v2026.12.21.0 的小米云播放器。点歌台的小米账号登录复用 Hub 公共认证后端 `hub/services/xiaomi_auth.py`（`sid="mijia"`），支持扫码授权、账号密码（含图形验证码与四种二次验证）以及 cURL / `passToken` 手动导入，并将取得的 `passToken` 交给 MIoT 加固后的 `/auth/token`（`setToken`）接口完成 `micoapi` 令牌兑换、音箱接口校验、原子写入以及 `login_method: "token"` 的 HTTP 401 自动续期。扫码授权链接用于在浏览器打开小米官方登录页；取消扫码或切换页签后，迟到的查询结果不再更新已取消的流程。Hub 对 MIoT 的其他适配还包括短曲换歌、L06A 的整曲定位及音箱进度回读。两者均附带 Apache-2.0 许可证，发布包保留 Songloft 的版权声明、MIoT 组件及其依赖的许可。音频处理使用固件提供的 FFmpeg 和 ffprobe。

Hub 的补丁将局域网访问限制为带 Songloft 凭据的本地歌曲播放请求，曲库和音箱管理接口只接受本机连接。构建脚本固定 Go 工具链、Songloft 源码和标签解析子模块的版本，并校验引擎与 MIoT 成品的 SHA-256。发行包在 `runtime/licenses/rebuild/` 内附带补丁、来源清单和构建脚本。[构建说明](../adapters/songloft/licenses/BUILD.md) · [Songloft 许可](https://github.com/songloft-org/songloft/blob/v2.13.16/LICENSE) · [MIoT 许可与使用说明](https://github.com/songloft-org/songloft-plugin-miot/blob/v2026.12.21.0/README.en.md)

## 4. Windows 备份伴侣

便携 ZIP 的 `licenses/` 目录收录了构建所用 Windows CPython、Tcl/Tk、Pillow 及其图像库、`six` 与 PyInstaller 的许可声明；系统托盘库 `pystray` 采用 LGPL-3.0-or-later，包内同步提供该库的原始 Python 源码、许可证以及使用修改后库重建 EXE 的步骤说明。对外发布伴侣时，同时提供对应版本的完整项目源码、依赖锁文件与 PyInstaller 构建脚本。[随包说明](../companion/pcbackup/licenses/README.txt) · [PyInstaller 引导程序许可例外](https://pyinstaller.org/en/stable/license.html)

## 5. MiSans 网页字体（按需运行期获取）

本项目代码仓库、演示站与 `.mihub` 安装包均不内置任何字体文件。在未预装 `MiSans` 的设备浏览器上为保持字形与排版一致，Hub 服务会在联网状态下静默通过 HTTP Range 请求从小米官方发行包 [`MiSans.zip`](https://hyperos.mi.com/font-download/MiSans.zip) 仅提取未经修改的 4 个原版 WOFF2 静态字重（`Regular`、`Medium`、`Semibold`、`Bold`，合计约 19 MB），保存至宿主机持久目录 `/data/plugin/plugin-hub/fonts/`，随后经动态 `./fonts.css` 由 Hub 与各插件同源共享复用。

- **许可与署名**：MiSans 版权归小米科技有限责任公司所有，依据[《MiSans 字体知识产权许可协议》](https://hyperos.mi.com/font-download/MiSans%E5%AD%97%E4%BD%93%E7%9F%A5%E8%AF%86%E4%BA%A7%E6%9D%83%E8%AE%B8%E5%8F%AF%E5%8D%8F%E8%AE%AE.pdf)全球免费商用并允许软件嵌入使用，但须保留注明、禁止修改字形或二次开发，亦不得单独再分发字体软件。协议记录统一留存在本仓库，不向用户设备额外拉取 PDF 副本。该字体不适用本项目主体的 `GPL-3.0-only` 许可；未下载完成或离线环境下界面平滑回退至平台系统无衬线字体，不影响功能使用。

## 6. 早期参考仓库及许可核对（2026-11-29 复核）

早期设计参考过下列两个小米 NAS 社区仓库。核心底座和插件适配器由本项目维护。下表保留两处历史参考的版本、用途与许可核对记录。

| 参考仓库 | 2026-11-06 调研时对应提交 | 提交日期 | 许可核查状态（2026-11-29 复核） | 参考方向 |
| :--- | :--- | :--- | :--- | :--- |
| `lvmaple/minas_plugin` | [`3f53223f5325742cc48876ffd1f786c066e5603d`](https://github.com/lvmaple/minas_plugin/tree/3f53223f5325742cc48876ffd1f786c066e5603d) | 2026-10-26 | 2026-11-18 已发布《minas_plugin 非商业许可 1.0》（涵盖 4 个插件目录） | 插件业务定位、持久化与部署思路 |
| `nijez/xiaomi-nas-plugin-market` | [`8cce2f1340ab07221072abad272beee5e0f9c715`](https://github.com/nijez/xiaomi-nas-plugin-market/tree/8cce2f1340ab07221072abad272beee5e0f9c715) | 2026-09-04 | 仓库默认分支未变，自编代码统一开源许可尚未最终明确 | 插件目录、`bundle-v1` 清单与安装事务思路 |

- **关于 `nijez/xiaomi-nas-plugin-market`**：作者尚未为仓库内自编代码明确通用开源许可（见[作者说明](https://github.com/nijez/xiaomi-nas-plugin-market/blob/8cce2f1340ab07221072abad272beee5e0f9c715/THIRD_PARTY_NOTICES.md#L9)），仓内随附组件（`WsgiDAV`、`Cheroot`、`Jinja2`、`Radix Icons` 等）保留各自上游声明；如需直接复制再分发作者自编部分仍须单独取得许可。
- **关于 `lvmaple/minas_plugin`**：原作者于 2026-11-18 为 `xiaomi-nas-plugin-sysmon/`、`xiaomi-nas-plugin-pcbackup/`、`xiaomi-nas-plugin-dockerctl/` 与 `xiaomi-nas-plugin-motrix/` 发布了《[minas_plugin 非商业许可 1.0](https://github.com/lvmaple/minas_plugin/blob/f36ed18973a6c81f060554901e3499b211ecbfe2/LICENSE)》，允许非商业聚合再分发并无需公开独立管理端源码，但明确排除上述四目录以外的根部署脚本、Docker/仪表盘含标图标及 Motrix 上游构建前端等第三方资产。
